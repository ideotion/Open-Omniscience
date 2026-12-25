"""Row 1365: the app reads a downloaded extract itself, piece by piece, and can stop and go on.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE PARENT HALF of ``src/osm/block_child.py``. Reader processes decode the file and hand back finished rows; this module, in the
app's own process, is the only one that opens ``osm.db``. So the passphrase never leaves the app, and a reader that is killed or
runs out of memory takes nothing with it.

ONE PIECE IS ONE TRANSACTION. The rows of a piece and the place reached (:data:`STATE_KEY` in the country's ``blob_json``) are
committed together, so a stop, a crash or a power cut costs at most the pieces in flight and never leaves a piece half counted.
The work files (the kept nodes' ids and positions, the kept ids the relations are tested against) are written and flushed BEFORE
that commit; a resumed read cuts them back to the length the last commit names, and starts again from the beginning when one is
shorter than that.

A SECOND READ COMPARES. A country already read stays readable: each piece's rows are compared with the stored ones over the same
stretch of ids, and only differences are written: new, changed, gone. Its date moves at the end, not before.

ONE OBJECT, ONE COUNTRY. ``osm_objects`` holds an object once. One that another country already holds (a border relation, a road
that runs through both, everything in an overlap of two borders) stays there: it is counted under ``shared`` for this country,
with the relations' ids, so a later removal of the other country can hand them over instead of losing them.

NO NETWORK. The file is on disk already.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import struct
import subprocess
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

from src.monitoring.secret_scrub import log_failure, record_text
from src.osm import pbf
from src.osm import tags as T
from src.osm.block_child import ANSWER_LIMIT, NODE, RELATION, STRUCTURAL, WAY
from src.osm.geometry import Border, BorderError, decode_rings
from src.osm.ingest import TAG_COLUMNS, IngestReport, country_codes
from src.osm.lane_work import LaneStopped, lane_work, waited_seconds
from src.osm.machine import machine_kind
from src.safety.children import WIPED, may_start
from src.utils.drive_flush import drive_flush

_LOG = logging.getLogger("osm.block_read")
_READER_SCRIPT = str(Path(__file__).with_name("block_child.py"))

READER_NAME = "blocks"
SORTED = "Sort.Type_then_ID"
#: Where an unfinished read's state is kept, inside the country's ``blob_json``: written in the same transaction as the rows.
STATE_KEY = "read"
STATE_VERSION = 1
#: Compressed bytes in one piece. Small enough that a stop loses seconds, large enough that a continent is a few thousand commits.
PIECE_BYTES = 8 * 1024 * 1024
#: Blocks of ways or relations in one piece (a published block holds about 8,000 objects). What a piece answers with follows the objects
#: and their corners, which few compressed bytes can stand for: buildings drawn alike, for one.
PIECE_BLOCKS = 24
#: Private memory one reader may use (its mapped work files are the system's to keep or drop). It holds one piece's rows.
READER_MEMORY = 1024 * 1024 * 1024
#: What a reader is counted at when deciding how many to start.
READER_ROOM = 400 * 1024 * 1024
MAX_READERS = 3
#: The most one answer may weigh, counted as it arrives: the child keeps to a lower figure, so this is met only by one that went wrong.
ANSWER_BYTES = 2 * ANSWER_LIMIT
#: Free disk below this stops the read, named, before the disk is full.
KEEP_FREE = 1024 * 1024 * 1024
COLUMNS: tuple[str, ...] = (*STRUCTURAL, *TAG_COLUMNS)
_TYPE, _ID, _COUNTRY, _KIND, _GEOM = (STRUCTURAL.index(c) for c in ("osm_type", "osm_id", "country_alpha3", "kind", "geom"))
_TYPES = "nwr"
#: Kinds a person may leave out of a country (the coordinator's ruling E of 2026-12-24); everything is kept unless they say so.
OPTIONAL_KINDS = ("building",)


class ReadStopped(Exception):  # noqa: N818 - an ending, not a fault
    """The read stopped at a safe point because it was asked to; it goes on from there."""


class ReadRefused(ValueError):
    """The read cannot start or go on; ``str(exc)`` is the sentence to show."""


DISK_FULL = "the disk is almost full; free some space, then continue"


class DiskFull(ReadRefused):
    """Stopped before the disk is full; it goes on once there is room."""


class FileChanged(ReadRefused):
    """The file is not the one the read began with."""


class ReaderFailed(RuntimeError):
    """A reader process ended or answered with an error."""


# --------------------------------------------------------------------------- #
#  the reader processes
# --------------------------------------------------------------------------- #
_LIVE: set[Reader] = set()
_LIVE_LOCK = threading.Lock()


def kill_live_readers() -> int:
    """End every reader now (the app is stopping, or its data is being erased). Returns how many were alive."""
    with _LIVE_LOCK:
        live = list(_LIVE)
    for r in live:
        r.kill()
    return len(live)


class Reader:
    """One ``block_child.py`` process: a request in, frames out."""

    def __init__(self, workdir: Path) -> None:
        from src.ingest import child_job
        from src.ingest.pdf import _child_env, _child_interpreter

        interpreter = _child_interpreter()
        if interpreter is None:
            raise ReadRefused("the map reader could not be started on this installation")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        self._proc = subprocess.Popen(  # noqa: S603 - fixed argv: an interpreter and our own script
            [interpreter, "-I", "-S", _READER_SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=_child_env(str(workdir)), cwd=str(workdir), close_fds=True, creationflags=flags, start_new_session=os.name != "nt",
        )
        self._child_job = child_job
        self._job = child_job.limit_child_memory(self._proc.pid, READER_MEMORY)
        if self._job is None and os.name == "nt":
            _LOG.warning("the map reader runs without a memory limit: Windows refused one")
        with _LIVE_LOCK:
            _LIVE.add(self)
        if not may_start():  # asked after it is on the list: a wipe that began meanwhile has ended it, or is seen here
            self.close()
            raise ReadRefused(WIPED)

    def _read(self, n: int) -> bytes:
        assert self._proc.stdout is not None
        data = self._proc.stdout.read(n)
        if len(data) != n:
            raise ReaderFailed("the map reader ended before it answered")
        return data

    def ask(self, request: dict[str, Any], on_progress: Callable[[int, int], None] | None = None) -> list[tuple[bytes, bytes]]:
        """Send one request; every frame of its answer, the closing one last. An error the reader names is raised by its own class."""
        assert self._proc.stdin is not None
        body = json.dumps({"memory_bytes": READER_MEMORY, **request}).encode()
        try:
            self._proc.stdin.write(struct.pack(">I", len(body)) + body)
            self._proc.stdin.flush()
        except (OSError, ValueError):
            raise ReaderFailed("the map reader ended before it was asked") from None
        frames: list[tuple[bytes, bytes]] = []
        weight = 0
        while True:
            tag, size = struct.unpack(">cI", self._read(5))
            weight += size if tag != b"S" else 0
            if max(weight, size) > ANSWER_BYTES:
                self.kill()
                raise pbf.PbfError("a stretch of this file stands for far more objects than a map file's does")
            payload = self._read(size)
            if tag == b"S":
                if on_progress is not None:
                    done, total = json.loads(payload)
                    on_progress(int(done), int(total))
                continue
            if tag == b"X":
                said = json.loads(payload)
                cls = {"NotInOrder": NotInOrder, "TruncatedExtract": pbf.TruncatedExtract,
                       "UnsupportedCompression": pbf.UnsupportedCompression}.get(said["class"])
                if cls is None and said["class"] in ("PbfError", "ValueError", "BorderError"):
                    cls = pbf.PbfError
                raise (cls or ReaderFailed)(said["text"] or f"the map reader stopped ({said['class']})")
            frames.append((tag, payload))
            if tag == b"E":
                return frames

    def kill(self) -> None:
        import signal

        if self._proc.poll() is None:
            if os.name != "nt":
                with suppress(OSError):
                    os.killpg(self._proc.pid, signal.SIGKILL)
            with suppress(OSError):
                self._proc.kill()

    def close(self) -> None:
        self.kill()
        with suppress(subprocess.TimeoutExpired):
            self._proc.wait(timeout=10)
        job, self._job = self._job, None  # closed once: Windows may have given the number to another handle by a second time
        if job is not None:
            self._child_job.close(job)
        for pipe in (self._proc.stdin, self._proc.stdout):
            if pipe is not None:
                with suppress(OSError):
                    pipe.close()
        with _LIVE_LOCK:
            _LIVE.discard(self)


class NotInOrder(pbf.PbfError):
    """The file does not list its objects in the usual order, so it cannot be read in pieces."""


def readers_for(room_bytes: int | None, cpus: int | None) -> int:
    """How many readers to run: one core is left to the app, and each is given room; one when nothing can be read."""
    by_cpu = max(1, (cpus or 1) - 1)
    by_room = 1 if room_bytes is None else max(1, room_bytes // READER_ROOM)
    return min(MAX_READERS, by_cpu, by_room)


class _Pool:
    """Readers answering in the order asked, a bounded number of answers ahead."""

    def __init__(self, n: int, workdir: Path, begin: dict[str, Any], stopping: Callable[[], bool]) -> None:
        self.n = n
        self._idle: queue.SimpleQueue[Reader] = queue.SimpleQueue()
        self._all: list[Reader] = []
        self._exec = ThreadPoolExecutor(max_workers=n, thread_name_prefix="oo-map-read")
        try:
            for _ in range(n):
                r = Reader(workdir)
                self._all.append(r)
                _ask_stoppable(r, {"op": "begin", **begin}, stopping, None)
                self._idle.put(r)
        except BaseException:
            self.close()
            raise

    def _one(self, request: dict[str, Any]) -> list[tuple[bytes, bytes]]:
        r = self._idle.get()
        try:
            return r.ask(request)
        finally:
            self._idle.put(r)

    def answers(self, requests: Iterable[dict[str, Any]], stopping: Callable[[], bool]):
        """``(request, frames)`` in order. Raises :class:`ReadStopped` between two answers once ``stopping`` says so."""
        waiting: deque[tuple[dict[str, Any], Future]] = deque()
        todo = iter(requests)
        while True:
            while len(waiting) < self.n + 1:
                req = next(todo, None)
                if req is None:
                    break
                waiting.append((req, self._exec.submit(self._one, req)))
            if not waiting:
                return
            req, fut = waiting.popleft()
            while True:
                if stopping():
                    raise ReadStopped
                with suppress(TimeoutError):
                    frames = fut.result(timeout=0.5)
                    break
            yield req, frames

    def close(self) -> None:
        for r in self._all:
            r.kill()
        self._exec.shutdown(wait=True, cancel_futures=True)
        for r in self._all:
            r.close()


# --------------------------------------------------------------------------- #
#  the work files
# --------------------------------------------------------------------------- #
class Work:
    """The four work files of one country, each a plain run of 8-byte entries appended piece by piece."""

    NAMES = {"ids": "nodes.ids", "positions": "nodes.pos", "kept_nodes": "kept-n.ids", "kept_ways": "kept-w.ids"}

    def __init__(self, folder: Path, alpha3: str) -> None:
        self.folder = folder
        self.paths = {k: folder / f"{alpha3}-{n}" for k, n in self.NAMES.items()}
        self._open: dict[str, Any] = {}
        self.counts = dict.fromkeys(self.NAMES, 0)

    def _elsewhere(self) -> bool:
        """The folder is a link, so what is in it is not the app's own: a wipe or an uninstall takes the link and leaves what it leads to."""
        return self.folder.is_symlink() or self.folder.is_junction()

    def start_at(self, counts: dict[str, int]) -> bool:
        """Cut each file back to the entries the last commit counted. False when one is shorter: it cannot be gone on from."""
        self.close()
        if self._elsewhere():
            raise ReadRefused("the osm_work folder in the data folder is a link to another place; remove the link, then read again")
        self.folder.mkdir(parents=True, exist_ok=True)
        for k, p in self.paths.items():
            if p.is_symlink():  # never written through: what it points at is not ours
                p.unlink()
            want = counts.get(k, 0) * 8
            have = p.stat().st_size if p.is_file() else 0
            if have < want:
                return False
            fh = open(p, "r+b" if p.is_file() else "w+b")  # noqa: SIM115 - held for the read, closed by ``close``
            fh.truncate(want)
            fh.seek(want)
            self._open[k] = fh
            self.counts[k] = counts.get(k, 0)
        return True

    def add(self, key: str, data: bytes) -> None:
        if data:
            self._open[key].write(data)
            self.counts[key] += len(data) // 8

    def flush(self) -> None:
        for fh in self._open.values():
            fh.flush()
            os.fsync(fh.fileno())
            drive_flush(fh.fileno())  # row 1074: on macOS, the drive's own cache too

    def close(self) -> None:
        for fh in self._open.values():
            with suppress(OSError):
                fh.close()
        self._open.clear()

    def remove(self) -> None:
        self.close()
        if self._elsewhere():
            return
        for p in self.paths.values():
            with suppress(OSError):
                p.unlink(missing_ok=True)

    def config(self) -> dict[str, Any]:
        return {
            "ids": str(self.paths["ids"]), "positions": str(self.paths["positions"]), "located": self.counts["ids"],
            "kept_nodes_path": str(self.paths["kept_nodes"]), "kept_nodes": self.counts["kept_nodes"],
            "kept_ways_path": str(self.paths["kept_ways"]), "kept_ways": self.counts["kept_ways"],
        }


# --------------------------------------------------------------------------- #
#  writing one piece
# --------------------------------------------------------------------------- #
_COLS = ", ".join(COLUMNS)
_UPDATE = f"UPDATE osm_objects SET {', '.join(f'{c} = ?' for c in COLUMNS)} WHERE id = ?"  # noqa: S608  # nosec B608 # likewise
_IN = 500
#: Stored objects looked at together by a second read.
#: How many ids of nodes, and of ways, one country keeps of those stored with another; past it only their number is kept.
SHARED_IDS = 5_000
HELD_PAGE = 20_000


class Row(NamedTuple):
    """One object as its reader answered it: the columns it fills, and their values in that order."""

    osm_id: int
    kind: str
    filled: tuple[int, ...]
    values: list[Any]

    def whole(self) -> tuple[Any, ...]:
        """Every column of the table, the empty ones as None."""
        out: list[Any] = [None] * len(COLUMNS)
        for k, v in zip(self.filled, self.values, strict=True):
            out[k] = v
        return tuple(out)


def _rows_of(frames: list[tuple[bytes, bytes]]) -> list[Row]:
    """The rows of one answer, each geometry put back in its place. A row of another width is refused: it was not written by our reader."""
    rows: list[Row] = []
    fresh: list[Row] = []
    for tag, payload in frames:
        if tag == b"R":
            shapes, said = json.loads(payload)
            alike = []
            for shape in shapes:
                filled = tuple(shape)
                if list(filled) != sorted(set(filled)) or not {_TYPE, _ID, _COUNTRY, _KIND} <= set(filled) or not 0 <= filled[0] <= filled[-1] < len(COLUMNS):
                    raise ReaderFailed("the map reader's answer does not have this table's columns")
                alike.append((filled, filled.index(_ID) + 1, filled.index(_KIND) + 1, len(filled) + 1))
            fresh = []
            for one in said:
                filled, at_id, at_kind, width = alike[one[0]]
                if len(one) != width:
                    raise ReaderFailed("the map reader's answer does not have this table's columns")
                fresh.append(Row(one[at_id], one[at_kind], filled, one[1:]))
        elif tag == b"G":
            at = 0
            for r in fresh:
                if _GEOM in r.filled:
                    k = r.filled.index(_GEOM)
                    n = r.values[k]
                    r.values[k] = payload[at : at + n]
                    at += n
            if at != len(payload):
                raise ReaderFailed("the map reader's shapes do not match its rows")
            rows.extend(fresh)
            fresh = []
    return rows


def _check_whose(rows: list[Row], kind: int, alpha3: str, first: int | None, last: int | None) -> None:
    """Every row is of the kind, the country and the stretch of ids that was asked for. A reader has read a file nobody vouches for, so its
    answer is not taken at its word."""
    at: dict[tuple[int, ...], tuple[int, int]] = {}
    for r in rows:
        if r.filled not in at:
            at[r.filled] = r.filled.index(_TYPE), r.filled.index(_COUNTRY)
        t, c = at[r.filled]
        if (
            type(r.osm_id) is not int or first is None or last is None or not first <= r.osm_id <= last
            or r.values[t] != _TYPES[kind] or r.values[c] != alpha3 or r.kind not in T.KINDS
        ):
            raise ReaderFailed("the map reader's answer is not about what it was asked")


def _shared_with_others(sql, osm_type: str, ids: list[int], alpha3: str) -> dict[int, str]:
    """Which of ``ids`` another country already holds, and which country."""
    out: dict[int, str] = {}
    for i in range(0, len(ids), _IN):
        part = ids[i : i + _IN]
        marks = ",".join("?" * len(part))
        out.update(sql(
            f"SELECT osm_id, country_alpha3 FROM osm_objects WHERE osm_type = ? AND osm_id IN ({marks}) AND country_alpha3 <> ?",  # noqa: S608  # nosec B608 # marks only
            (osm_type, *part, alpha3),
        ).fetchall())
    return out


def _insert(sql, rows: list[Row]) -> int:
    """Insert rows, those another country holds left out, and answer how many went in. An object fills about ten of the table's 130 columns,
    so rows filling the same ones go in together, naming only those: binding 120 empty values a row took over half of a read's time."""
    alike: dict[tuple[int, ...], list[tuple[Any, ...]]] = {}
    for r in rows:
        alike.setdefault(r.filled, []).append(tuple(r.values))
    done = 0
    for filled, group in alike.items():
        names, marks = ", ".join([COLUMNS[k] for k in filled]), ", ".join("?" * len(filled))
        done += sql(
            f"INSERT OR IGNORE INTO osm_objects ({names}) VALUES ({marks})",  # noqa: S608  # nosec B608 # the table's own column names
            group,
        ).rowcount
    return done


def _put(state: dict[str, Any], sql, kind: int, rows: list[Row], alpha3: str) -> None:
    """Insert new rows; the ones another country holds are counted for it instead."""
    if not rows:
        return
    counts = state["counts"]
    for r in rows:
        counts[r.kind] = counts.get(r.kind, 0) + 1
    if _insert(sql, rows) != len(rows):
        count_shared(sql, _TYPES[kind], {r.osm_id: r.kind for r in rows}, alpha3, counts, state["shared"])


def count_shared(sql, osm_type: str, kinds: dict[int, str], alpha3: str, counts: dict[str, int], shared: dict[str, Any]) -> None:
    """Move the objects another country already holds from this country's ``counts`` to ``shared``. ``kinds`` is id to kind."""
    for oid, other in _shared_with_others(sql, osm_type, list(kinds), alpha3).items():
        counts[kinds[oid]] -= 1
        _stored_with(shared, other, osm_type, oid)


def _stored_with(shared: dict[str, Any], holder: str, osm_type: str, oid: int) -> None:
    entry = shared.setdefault(holder, {"n": 0, "w": 0, "r": []})
    if osm_type == "r":
        entry["r"].append(oid)
        return
    entry[osm_type] += 1
    ids = entry.setdefault("ids", {}).setdefault(osm_type, [])
    if len(ids) < SHARED_IDS:
        ids.append(oid)


def _known(entry: dict[str, Any], osm_type: str) -> set[int] | None:
    """The ids of the nodes or ways one ``shared`` entry counts, or None when they are not all known (too many, or an older row)."""
    ids = (entry.get("ids") or {}).get(osm_type) or []
    return set(ids) if len(ids) == entry[osm_type] else None


@lru_cache(maxsize=4)
def _border(rings: bytes) -> Border:
    return Border(decode_rings(rings))


def _take_shared(counts: dict[str, Any], lost_key: str | None, holder: str, gone: dict[str, set[int]], points, rings: bytes | None) -> bool:
    """Move what ``holder`` gave up from ``counts["shared"]`` to ``counts[lost_key]``; with no key it only leaves "shared", because it is
    gone from the map itself. True when something moved.

    By id. Where not every id of the nodes or ways is known, those whose last position lies inside this country's border are counted."""
    entry = (counts.get("shared") or {}).get(holder)
    if not entry:
        return False
    relations = gone["r"] & set(entry["r"])
    entry["r"] = [i for i in entry["r"] if i not in relations]
    lost = len(relations)
    named = [f"r{i}" for i in sorted(relations)]
    for t in "nw":
        known = _known(entry, t)
        if known is not None:
            n = len(known & gone[t])
            if n:
                entry["ids"][t] = [i for i in entry["ids"][t] if i not in gone[t]]
                named += [f"{t}{i}" for i in sorted(known & gone[t])]
        elif points[t] and rings:
            inside = _border(rings)
            n = min(entry[t], sum(inside.contains(lat, lon) for lat, lon in points[t]))
            if n:
                (entry.get("ids") or {}).pop(t, None)  # which of them went is not known, so the ids kept no longer say who is left
        else:
            n = 0
        entry[t] -= n
        lost += n
    if lost and lost_key is not None:
        _miss(counts, lost_key, lost, named)
    return lost > 0


def _miss(counts: dict[str, Any], lost_key: str, n: int, named: list[str]) -> None:
    """Count ``n`` more as missing, and keep which ones they are as far as that is known (:func:`come_back` takes them off again)."""
    counts[lost_key] = counts.get(lost_key, 0) + n
    if named:
        ids = counts.setdefault(f"{lost_key}_ids", [])
        ids += named[: max(0, SHARED_IDS - len(ids))]


def missing_ids(country) -> frozenset[str]:
    """The objects this country misses that are known by type and id (``"r101"``)."""
    return frozenset(_loads(country.counts_json).get("missing_ids") or ())


def come_back(country, found: set[str]) -> None:
    """These of :func:`missing_ids` are missed no longer: a daily file brought them here, or they are none of this country's any more."""
    counts = _loads(country.counts_json)
    ids = [i for i in counts.get("missing_ids") or () if i not in found]
    counts["missing"] = max(0, counts.get("missing", 0) - (len(counts.get("missing_ids") or ()) - len(ids)))
    counts["missing_ids"] = ids
    country.counts_json = json.dumps(counts, sort_keys=True)


def tell_the_others(s, alpha3: str, gone: Sequence[tuple[str, int, float | None, float | None]], *, off_the_map: bool = False) -> None:
    """Objects this country no longer holds, which another country may count as stored here: that country now misses them, and its row says
    so. Both its own counts and those of a read of it that is not finished are corrected. ``off_the_map``: they were deleted from
    OpenStreetMap, are of no kept kind any more or are stored elsewhere, so nobody misses them."""
    from src.osm.lane_models import OsmCountry

    ids: dict[str, set[int]] = {t: {i for typ, i, _a, _o in gone if typ == t} for t in _TYPES}
    points = {t: [(a, o) for typ, _i, a, o in gone if typ == t and a is not None and o is not None] for t in "nw"}
    for other in s.query(OsmCountry).filter(OsmCountry.alpha3 != alpha3):
        counts, blob = _loads(other.counts_json), _loads(other.blob_json)
        if _take_shared(counts, None if off_the_map else "missing", alpha3, ids, points, other.border_rings):
            other.counts_json = json.dumps(counts, sort_keys=True)
        state = blob.get(STATE_KEY)
        if isinstance(state, dict) and state.get("border"):
            rings = bytes.fromhex(state["border"]["rings_hex"])
            if _take_shared(state, None if off_the_map else "lost", alpha3, ids, points, rings):
                other.blob_json = json.dumps(blob, sort_keys=True)


def check_what_others_count(s, alpha3: str) -> None:
    """This country's objects stand anew. What another country counts as stored here, by id, and is nowhere is missing for that country;
    what a third one holds by now is counted as stored with that one. A read that starts over deletes everything first, so its own deletions cannot say it object by object."""
    from src.osm.lane_models import OsmCountry

    def counted(said: dict[str, Any]) -> dict[str, set[int]]:
        entry = (said.get("shared") or {}).get(alpha3)
        return {t: set(entry["r"] if t == "r" else _known(entry, t) or ()) for t in _TYPES} if entry else {}

    rows = [(o, _loads(o.counts_json), _loads(o.blob_json)) for o in s.query(OsmCountry).filter(OsmCountry.alpha3 != alpha3)]
    wanted: dict[str, set[int]] = {t: set() for t in _TYPES}
    for _other, counts, blob in rows:
        for said in (counts, blob.get(STATE_KEY) or {}):
            for t, ids in counted(said).items():
                wanted[t] |= ids
    sql = runner(s)
    held = {t: _holders(sql, t, sorted(wanted[t])) for t in _TYPES}
    for other, counts, blob in rows:
        moved = False
        for said in (counts, blob.get(STATE_KEY) or {}):
            for t, ids in counted(said).items():
                for i in sorted(ids):
                    holder = held[t].get(i, alpha3)
                    if holder not in (alpha3, other.alpha3):
                        _stored_with(said["shared"], holder, t, i)
                        moved = True
        if moved:
            other.counts_json = json.dumps(counts, sort_keys=True)
            other.blob_json = json.dumps(blob, sort_keys=True) if blob else other.blob_json
    missed = [(t, i, None, None) for t in _TYPES for i in sorted(wanted[t]) if i not in held[t]]
    elsewhere = [(t, i, None, None) for t in _TYPES for i in sorted(wanted[t]) if held[t].get(i, alpha3) != alpha3]
    if missed:
        tell_the_others(s, alpha3, missed)
    if elsewhere:
        tell_the_others(s, alpha3, elsewhere, off_the_map=True)


def _holders(sql, osm_type: str, ids: list[int]) -> dict[int, str]:
    out: dict[int, str] = {}
    for i in range(0, len(ids), _IN):
        part = ids[i : i + _IN]
        out.update(tuple(r) for r in sql(
            f"SELECT osm_id, country_alpha3 FROM osm_objects WHERE osm_type = ? AND osm_id IN ({','.join('?' * len(part))})",  # noqa: S608  # nosec B608 # marks only
            (osm_type, *part),
        ))
    return out


def _drop(sql, ids: list[int]) -> None:
    """Delete objects by row id, with their boxes on the map."""
    if not ids:
        return
    values = [(i,) for i in ids]
    if sql("SELECT 1 FROM sqlite_master WHERE name = 'osm_rtree'").first():
        sql("DELETE FROM osm_rtree WHERE id = ?", values)
    sql("DELETE FROM osm_objects WHERE id = ?", values)


def _stored(sql, osm_type: str, ids: list[int], alpha3: str) -> dict[int, tuple[Any, ...]]:
    """This country's stored rows among ``ids``, whole and with their row ids, by OpenStreetMap id."""
    out: dict[int, tuple[Any, ...]] = {}
    for i in range(0, len(ids), _IN):
        part = ids[i : i + _IN]
        for r in sql(
            f"SELECT id, {_COLS} FROM osm_objects WHERE osm_type = ? AND osm_id IN ({','.join('?' * len(part))}) AND country_alpha3 = ?",  # noqa: S608  # nosec B608 # marks and column names
            (osm_type, *part, alpha3),
        ):
            out[r[1 + _ID]] = tuple(r)
    return out


def _held_between(sql, osm_type: str, after: int | None, last: int | None, alpha3: str):
    """This country's stored objects above ``after`` and up to ``last`` (None = no bound), a page at a time: ``(id, osm_id, kind, lat, lon)``.

    A page and not the whole stretch: a file with few objects read over a large country would otherwise bring all of it into memory."""
    low, high = -(2**63) if after is None else after, 2**63 - 1 if last is None else last
    while True:
        page = sql(  # the plus keeps SQLite on the (osm_type, osm_id) index, where the page is one short run
            "SELECT id, osm_id, kind, lat, lon FROM osm_objects WHERE osm_type = ? AND osm_id > ? AND osm_id <= ? "
            "AND +country_alpha3 = ? ORDER BY osm_id LIMIT ?",
            (osm_type, low, high, alpha3, HELD_PAGE),
        ).fetchall()
        if page:
            yield page
        if len(page) < HELD_PAGE:
            return
        low = page[-1][1]


def _renew(state: dict[str, Any], s, kind: int, rows: list[Row], alpha3: str, last: int | None) -> None:
    """Bring the stored objects of one stretch of ids (above the last piece's, up to ``last``; None = to the end) to this file's rows."""
    sql = runner(s)
    osm_type = _TYPES[kind]
    changes = state["changes"]
    held = state["held"]  # what each kind gains or loses here, so the country's own counts stay true while the read runs (a backup compares them)
    new: list[Row] = []
    for i in range(0, len(rows), HELD_PAGE):
        some = rows[i : i + HELD_PAGE]
        stored = _stored(sql, osm_type, [r.osm_id for r in some], alpha3)
        changed: list[tuple[Any, ...]] = []
        for row in some:
            old = stored.get(row.osm_id)
            if old is None:
                new.append(row)
                continue
            state["counts"][row.kind] = state["counts"].get(row.kind, 0) + 1
            now = row.whole()
            if old[1:] != now:
                changed.append((*now, old[0]))
                held[old[1 + _KIND]] = held.get(old[1 + _KIND], 0) - 1
                held[row.kind] = held.get(row.kind, 0) + 1
        if changed:
            sql(_UPDATE, changed)
        changes["changed"] += len(changed)
    here = {r.osm_id for r in rows}
    # The indexes still answer from the old rows while this read runs, and SQLite gives the highest row's id to the next insert once that row
    # is deleted. So the highest one is kept until ``_finish``, and no index row ever points at another object.
    top = sql("SELECT max(id) FROM osm_objects").scalar()
    for page in _held_between(sql, osm_type, state["compared"][osm_type], last, alpha3):
        gone = [r for r in page if r[1] not in here]
        if not gone:
            continue
        tell_the_others(s, alpha3, [(osm_type, oid, lat, lon) for rid, oid, _kind, lat, lon in gone if rid != top])
        for r in gone:
            if r[0] == top:
                state["delete_last"].append(top)
            else:
                held[r[2]] = held.get(r[2], 0) - 1
        _drop(sql, [r[0] for r in gone if r[0] != top])
        changes["gone"] += len(gone)
    before = {k: state["counts"].get(k, 0) for k in T.KINDS}
    _put(state, sql, kind, new, alpha3)
    for k, n in before.items():
        added = state["counts"].get(k, 0) - n
        changes["appeared"] += added
        held[k] = held.get(k, 0) + added
    if last is not None:
        state["compared"][osm_type] = last


# --------------------------------------------------------------------------- #
#  the state of an unfinished read
# --------------------------------------------------------------------------- #
def _take_corrections(state: dict[str, Any], row) -> None:
    """What another country's work wrote into this read's saved state since the last piece (:func:`tell_the_others`, :func:`clear`) is
    taken over before the state is written again. Called inside ``lane_work`` and the transaction that then saves."""
    stored = _loads(row.blob_json).get(STATE_KEY)
    if isinstance(stored, dict) and stored.get("started_at") == state["started_at"]:
        state["shared"] = stored["shared"]
        state["lost"], state["lost_ids"] = stored.get("lost", 0), stored.get("lost_ids", [])


def _file_facts(path: Path, sequence: int | None) -> dict[str, Any]:
    st = path.stat()
    return {"name": path.name, "bytes": st.st_size, "mtime_ns": st.st_mtime_ns, "sequence": sequence}


def _loads(text: str | None) -> dict[str, Any]:
    try:
        got = json.loads(text) if text else {}
    except ValueError:
        got = {}
    return got if isinstance(got, dict) else {}


def unfinished(country) -> dict[str, Any] | None:
    """The state an ``osm_countries`` row keeps of a read that did not finish, or None."""
    state = _loads(country.blob_json).get(STATE_KEY)
    return state if isinstance(state, dict) and state.get("v") == STATE_VERSION else None


def left_out(country) -> tuple[str, ...]:
    """The kinds a person chose to leave out of this country, as its last read recorded them."""
    got = _loads(country.counts_json if country is not None else None).get("left_out_kinds")
    return tuple(k for k in got if k in OPTIONAL_KINDS) if isinstance(got, list) else ()


def missing(country) -> int:
    """How many objects this country lost because another country that held them was removed; reading it again brings them back."""
    n = _loads(country.counts_json).get("missing")
    return n if isinstance(n, int) else 0


def sound(counts: Any, blob: Any) -> bool:
    """What a country's row from a backup says about shared objects and about a read that did not finish has the shape written here:
    the daily updates and the reads of every other country go through it."""
    def whole(n: Any) -> bool:
        return isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 1 << 63  # SQLite holds no larger number, and would refuse every later read

    def ids(some: Any) -> bool:
        return isinstance(some, list) and all(whole(i) for i in some)

    for entry in (counts.get("shared") or {}).values():
        if not (whole(entry["n"]) and whole(entry["w"]) and ids(entry["r"]) and all(t in "nw" and ids(v) for t, v in entry.get("ids", {}).items())):
            return False
    named = counts.get("missing_ids", [])
    if not whole(counts.get("missing", 0)) or not isinstance(named, list) or not all(isinstance(i, str) for i in named):
        return False
    if STATE_KEY not in blob:
        return True
    state = blob[STATE_KEY]
    border = state["border"]
    decode_rings(bytes.fromhex(border["rings_hex"]))
    return (
        state["v"] == STATE_VERSION and state["renewal"] is True and whole(state["at"]) and isinstance(state["leave_out"], list)
        and set(state["leave_out"]) <= set(OPTIONAL_KINDS) and isinstance(state.get("half", False), bool)
    )


def half_done(country) -> bool:
    """A second read of this country stopped after it had changed some of the objects: they stand at two dates until a read ends. A read
    that had to start over (another file, lost work files) carries the mark on, because the objects are still what the first one left."""
    state = unfinished(country)
    return state is not None and bool(state["renewal"]) and bool(state["at"] or state.get("half"))


def percent_read(state: dict[str, Any] | None) -> float | None:
    """How much of the file an unfinished read has been through; None before the first piece."""
    if not state or not state.get("file", {}).get("bytes") or not state.get("at"):
        return None
    return round(min(100.0, 100.0 * state["at"] / state["file"]["bytes"]), 1)


def forget(alpha3: str) -> None:
    """Drop an unfinished read's state and its work files. The rows stay: a next read replaces them, or a renewed country keeps them."""
    from src.osm.lane_models import OsmCountry
    from src.paths import data_dir
    from src.versioned import store

    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        if row is not None:
            blob = _loads(row.blob_json)
            if blob.pop(STATE_KEY, None) is not None:
                row.blob_json = json.dumps(blob, sort_keys=True) if blob else None
    Work(data_dir() / "osm_work", alpha3).remove()


def tracked(s, alpha3: str) -> bool:
    """The country was read before and has changes on record (daily files, or its history): those are not found again by reading a file."""
    from src.osm.lane_models import OsmDiffRun, OsmHistoryCut, OsmTagChange

    return any(
        s.query(col).filter(col == alpha3).first() is not None
        for col in (OsmDiffRun.alpha3, OsmTagChange.country_alpha3, OsmHistoryCut.alpha3)
    )


def all_lost(counts: dict[str, Any], lost_key: str, holder: str) -> bool:
    """Everything ``counts`` says is stored with ``holder`` is going: counted as lost. True when there was an entry."""
    entry = (counts.get("shared") or {}).pop(holder, None)
    if entry is None:
        return False
    named = [f"r{i}" for i in entry["r"]] + [f"{t}{i}" for t in "nw" for i in sorted(_known(entry, t) or ())]
    _miss(counts, lost_key, entry["n"] + entry["w"] + len(entry["r"]), named)
    return True


def clear(alpha3: str, *, stopping: Callable[[], bool] = lambda: False) -> int:
    """Remove a first read that did not finish: its objects, its row and its work files. Returns how many objects went.

    Refused for a country that is complete: removing one is another act, with its own consequences. An object another country counted as
    held here (``shared``) goes with it, so that country's row says how many it now misses, and reading it again brings them back."""
    from src.osm.ingest import _clear_derived
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    with lane_work(stopping), store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        if row is None:
            return 0
        if row.status == "complete":
            raise ReadRefused("this country is read; only a read that did not finish can be removed here")
        if tracked(s, alpha3):
            raise ReadRefused("this country holds recorded changes, so it is not removed here")
        _clear_derived(s, alpha3)
        # The place reached goes with the first of them: a removal that stops half way must not leave a read that seems to go on.
        blob = _loads(row.blob_json)
        blob.pop(STATE_KEY, None)
        row.blob_json = json.dumps(blob, sort_keys=True) if blob else None
        for other in s.query(OsmCountry).filter(OsmCountry.alpha3 != alpha3):
            counts, blob = _loads(other.counts_json), _loads(other.blob_json)
            if all_lost(counts, "missing", alpha3):
                other.counts_json = json.dumps(counts, sort_keys=True)
            if isinstance(blob.get(STATE_KEY), dict) and all_lost(blob[STATE_KEY], "lost", alpha3):
                other.blob_json = json.dumps(blob, sort_keys=True)
    removed = 0
    while True:
        if stopping():
            raise ReadStopped
        with lane_work(stopping), store.lane_session("osm") as s:
            n = runner(s)(
                "DELETE FROM osm_objects WHERE id IN (SELECT id FROM osm_objects WHERE country_alpha3 = ? LIMIT 20000)", (alpha3,)
            ).rowcount
        removed += n
        if n == 0:
            break
    forget(alpha3)
    with store.lane_session("osm") as s:
        s.query(OsmCountry).filter_by(alpha3=alpha3).delete()
    return removed


# --------------------------------------------------------------------------- #
#  the read
# --------------------------------------------------------------------------- #
def can_read(path: Path) -> bool:
    """The file says it is in the usual order, so it can be read in pieces."""
    return SORTED in pbf.read_header(path).optional_features


def _pieces(spans: array, first: int, last: int, start_at: int, most: int | None = None):
    """``(start, end)`` offsets of the pieces from blob ``first`` to ``last``, from the byte ``start_at`` on, of at most ``most`` blobs."""
    start = end = None
    blobs = 0
    for i in range(first, last):
        a, b = spans[2 * i], spans[2 * i + 1]
        if a < start_at:
            continue
        if start is None:
            start, blobs = a, 0
        end = b
        blobs += 1
        if end - start >= PIECE_BYTES or blobs == most:
            yield start, end
            start = None
    if start is not None:
        yield start, end


def read_country(
    extract_path: str | Path,
    country: str,
    *,
    leave_out: Iterable[str] = (),
    readers: int | None = None,
    stopping: Callable[[], bool] = lambda: False,
    on_progress: Callable[[str, int, int, int], None] | None = None,
    free_disk: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
    on_complete: Callable[[IngestReport], None] | None = None,
) -> IngestReport:
    """Read ``country`` out of ``extract_path`` into ``osm.db``, or go on with a read of the same file that stopped.

    ``on_progress(phase, done, total, kept)``: ``look`` (finding the pieces), ``read`` (bytes of the file gone through) and
    ``index``. Raises :class:`ReadStopped` when ``stopping`` says so: everything committed stays, and the next call goes on.
    A read of a country already complete compares and keeps it readable; a first read shows nothing until it ends.
    ``on_complete(report)`` is called once the objects stand, before the indexes: those can be stopped, and the read is then still done.
    """
    from src.osm.lane_models import OsmCountry, osm_objects_table
    from src.osm.reader import memory_room
    from src.paths import data_dir
    from src.versioned import store

    alpha2, alpha3 = country_codes(country)
    path = Path(extract_path).resolve()  # the readers work in another folder
    out_kinds = sorted({k for k in leave_out if k in OPTIONAL_KINDS})
    hdr = pbf.read_header(path)
    if SORTED not in hdr.optional_features:
        raise NotInOrder("this file does not say that its objects are in the usual order, so the app cannot read it in pieces")
    file = _file_facts(path, hdr.replication_sequence)
    report = IngestReport(alpha2=alpha2, alpha3=alpha3, reader=READER_NAME)
    work_dir = data_dir() / "osm_work"
    work = Work(work_dir, alpha3)
    t0 = time.monotonic()

    def tell(phase: str, done: int, total: int, kept: int = 0) -> None:
        if on_progress is not None:
            on_progress(phase, done, total, kept)

    store.create_lane("osm")
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        state = unfinished(row) if row is not None else None
        renewal = row is not None and row.status == "complete"
        half = row is not None and half_done(row)
        if state is not None and (state["file"] != file or state["leave_out"] != out_kinds or bool(state["renewal"]) != renewal):
            state = None  # another file, or another choice: what was read of the old one is not a beginning of this one
        if state is not None and not work.start_at(state["work"]):
            state = None
        if state is None:
            work.start_at({})
            state = {
                "v": STATE_VERSION, "file": file, "leave_out": out_kinds, "renewal": renewal, "border": None, "at": 0, "kind": NODE,
                "work": dict(work.counts), "counts": dict.fromkeys(T.KINDS, 0), "shared": {}, "seconds": 0.0, "last_id": None,
                "compared": {"n": None, "w": None, "r": None}, "changes": {"appeared": 0, "changed": 0, "gone": 0}, "delete_last": [], "held": {}, "half": half,
                "started_at": datetime.now(UTC).isoformat(),
            }
        fresh = state["border"] is None
    before, waited = float(state["seconds"]), waited_seconds()

    def spent() -> float:
        # Without the time spent waiting for another job's work on the store: the estimates of later reads are corrected by this figure.
        return round(before + time.monotonic() - t0 - (waited_seconds() - waited), 3)

    def save(row) -> None:
        state["seconds"] = spent()
        moved, state["held"] = state["held"], {}
        if any(moved.values()):
            counts = _loads(row.counts_json)
            row.counts_json = json.dumps({**counts, **{k: counts.get(k, 0) + n for k, n in moved.items()}}, sort_keys=True)
        row.blob_json = json.dumps({**{k: v for k, v in _loads(row.blob_json).items() if k != STATE_KEY}, STATE_KEY: state}, sort_keys=True)

    pool: _Pool | None = None
    try:
        # -- where the pieces are, and the border ------------------------ #
        tell("look", 0, file["bytes"])
        looker = Reader(work_dir)
        try:
            frames = _ask_stoppable(looker, {"op": "look", "path": str(path), "alpha2": alpha2, "border": fresh}, stopping,
                                    lambda d, t: tell("look", d, t))
        finally:
            looker.close()
        spans = array("q")
        spans.frombytes(next(p for tag, p in frames if tag == b"B"))
        found = json.loads(frames[-1][1])
        if fresh:
            facts = found["border"]
            if facts.get("missing"):
                raise BorderError(
                    f"{path.name} carries no admin_level=2 boundary relation tagged ISO3166-1:alpha2={alpha2}; "
                    "this extract does not contain that country"
                )
            if not facts.get("rings_hex"):
                raise BorderError(
                    f"the {alpha2} border relation {facts['relation_id']} in {path.name} could not be closed into a ring "
                    f"({facts['member_ways']} member ways, {facts['ways_found']} found, {facts['segments_left_open']} left open)"
                )
            state["border"] = facts
        facts = state["border"]
        rings = bytes.fromhex(facts["rings_hex"])
        with lane_work(stopping), store.lane_session("osm") as s:
            row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none() or OsmCountry(alpha2=alpha2, alpha3=alpha3)
            if not state["renewal"]:
                # A first read (or one after a failure): hidden from every reader until it ends.
                if fresh:
                    from sqlalchemy import delete

                    from src.osm.ingest import _clear_derived

                    _clear_derived(s, alpha3)
                    s.execute(delete(osm_objects_table).where(osm_objects_table.c.country_alpha3 == alpha3))
                    row.counts_json = row.border_json = row.border_rings = None
                    row.diff_sequence = row.diff_timestamp = None
                    row.finished_at = None
                    row.ingest_seconds = None
                    row.started_at = datetime.now(UTC)
                row.status, row.error = "ingesting", None
                row.extract_name, row.extract_bytes = path.name, file["bytes"]
                row.extract_vintage, row.extract_sequence = hdr.replication_timestamp, hdr.replication_sequence
                row.reader = READER_NAME
            _take_corrections(state, row)
            save(row)
            s.add(row)

        # -- the pieces --------------------------------------------------- #
        n = readers if readers is not None else readers_for(memory_room()["room_bytes"], os.cpu_count())
        ends = (0, int(found["ways"]), int(found["relations"]), len(spans) // 2)
        for kind in (NODE, WAY, RELATION):
            if kind < state["kind"]:
                continue
            if _file_facts(path, hdr.replication_sequence) != file:
                raise FileChanged("the file changed while it was being read; read it again")
            if pool is not None:
                pool.close()
                pool = None
            requests = [
                {"op": "piece", "kind": kind, "start": a, "end": b}
                for a, b in _pieces(spans, ends[kind], ends[kind + 1], state["at"], None if kind == NODE else PIECE_BLOCKS)
            ]
            if requests:
                pool = _Pool(min(n, len(requests)), work_dir, {
                    "path": str(path), "alpha3": alpha3, "leave_out": out_kinds, "rings_hex": facts["rings_hex"],
                    "relation_id": facts["relation_id"], "tag_columns": list(TAG_COLUMNS), "work": work.config(),
                }, stopping)
                for req, frames in pool.answers(requests, stopping):
                    if free_disk(work_dir) < KEEP_FREE + 2 * sum(len(p) for _t, p in frames):
                        raise DiskFull(DISK_FULL)
                    _commit_piece(state, kind, req["end"], frames, alpha3, work, save, stopping)
                    tell("read", req["end"], file["bytes"], sum(state["counts"].get(k, 0) for k in T.KINDS))
            # The kind is finished: in a second read, what is stored past the last id of this file is gone.
            with lane_work(stopping), store.lane_session("osm") as s:
                row = s.query(OsmCountry).filter_by(alpha3=alpha3).one()
                _take_corrections(state, row)
                if state["renewal"]:
                    _renew(state, s, kind, [], alpha3, None)
                state["kind"], state["last_id"] = kind + 1, None
                save(row)
        if _file_facts(path, hdr.replication_sequence) != file:
            raise FileChanged("the file changed while it was being read; read it again")
        _finish(state, alpha3, path, hdr, rings, report, spent(), stopping)
    except LaneStopped:
        raise ReadStopped from None
    except ReadStopped:
        raise
    except Exception as exc:
        said = record_text(exc, typed=True)
        report.status, report.error = "failed", said
        _LOG.warning("reading %s out of %s stopped: %s", alpha3, path.name, said)
        useless = isinstance(exc, pbf.PbfError | FileChanged | BorderError)
        _record_failure(alpha3, state, said, useless=useless)
        if useless:
            if pool is not None:
                pool.close()  # the readers have the work files open, and Windows deletes no open file
                pool = None
            work.remove()
        raise
    finally:
        if pool is not None:
            pool.close()
        work.close()
    work.remove()
    if on_complete is not None:
        on_complete(report)
    tell("index", file["bytes"], file["bytes"], sum(state["counts"].get(k, 0) for k in T.KINDS))
    _build_indexes(alpha3, report, stopping, lambda: free_disk(work_dir))
    return report


def _ask_stoppable(reader: Reader, request: dict[str, Any], stopping, on_progress) -> list[tuple[bytes, bytes]]:
    """One long request that ``stopping`` can end: the reader is killed, and nothing was written."""
    done: queue.SimpleQueue[Any] = queue.SimpleQueue()

    def work() -> None:
        try:
            done.put(reader.ask(request, on_progress))
        except BaseException as exc:  # noqa: BLE001 - carried to the caller's thread
            done.put(exc)

    t = threading.Thread(target=work, name="oo-map-look", daemon=True)
    t.start()
    while True:
        try:
            got = done.get(timeout=0.5)
            break
        except queue.Empty:
            if stopping():
                reader.kill()
                t.join(timeout=10)
                raise ReadStopped from None
    if isinstance(got, BaseException):
        raise got
    return got


def runner(s) -> Callable[..., Any]:
    """The lane's own connection, taking a statement and either one row of values or a list of them."""
    conn = s.connection()

    def run(statement: str, values: Any = ()) -> Any:
        return conn.exec_driver_sql(statement, values)

    return run


def _commit_piece(state: dict[str, Any], kind: int, end: int, frames, alpha3: str, work: Work, save, stopping: Callable[[], bool]) -> None:
    """The work files first, then the rows, the counts and the place reached, in one transaction."""
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    rows = _rows_of(frames)
    said = json.loads(frames[-1][1])
    first, last = said["first"], said["last"]
    if first is not None and state["last_id"] is not None and first <= state["last_id"]:
        raise NotInOrder("this file does not list its objects by ascending id")
    _check_whose(rows, kind, alpha3, first, last)
    kept = array("q", (r.osm_id for r in rows))
    for tag, payload in frames:
        if tag == b"I":
            work.add("ids", payload)
        elif tag == b"L":
            kept.frombytes(payload)
        elif tag == b"P":
            work.add("positions", payload)
    if kind != RELATION:
        work.add("kept_nodes" if kind == NODE else "kept_ways", array("q", sorted(kept)).tobytes())
    work.flush()
    with lane_work(stopping), store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one()
        _take_corrections(state, row)
        if state["renewal"]:
            if last is not None:
                _renew(state, s, kind, rows, alpha3, last)
        else:
            _put(state, runner(s), kind, rows, alpha3)
        for k, v in said["counts"].items():
            if k not in T.KINDS:
                state["counts"][k] = state["counts"].get(k, 0) + v
        state["at"], state["kind"], state["work"] = end, kind, dict(work.counts)
        if last is not None:
            state["last_id"] = last
        save(row)


def _finish(state: dict[str, Any], alpha3: str, path: Path, hdr, rings: bytes, report: IngestReport, seconds: float, stopping: Callable[[], bool]) -> None:
    from src.osm.ingest import _country_name
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    report.name = _country_name(state["border"]["relation_id"])
    with lane_work(stopping), store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one()
        _take_corrections(state, row)
        sql = runner(s)
        if last := state["delete_last"]:
            # The others are told of it now that it goes: one read while it was still here counted it as stored with this country.
            tell_the_others(s, alpha3, [tuple(r) for r in sql(
                f"SELECT osm_type, osm_id, lat, lon FROM osm_objects WHERE id IN ({','.join('?' * len(last))}) AND country_alpha3 = ?",  # noqa: S608  # nosec B608 # marks only
                (*last, alpha3),
            )])
        _drop(sql, last)
        counts: dict[str, Any] = {k: v for k, v in state["counts"].items() if k != "extended_bytes"}
        if state["shared"]:
            counts["shared"] = state["shared"]
        if state["leave_out"]:
            counts["left_out_kinds"] = state["leave_out"]
        if state.get("lost"):  # the country holding them gave them up while this one was being read
            counts["missing"], counts["missing_ids"] = state["lost"], state.get("lost_ids", [])
        facts = {k: v for k, v in state["border"].items() if k != "rings_hex"}
        report.counts, report.border, report.status, report.seconds = counts, facts, "complete", seconds
        report.blob = {"objects": sum(counts.get(k, 0) for k in T.KINDS), "extended_bytes": state["counts"].get("extended_bytes", 0)}
        if state["renewal"]:
            report.blob["changes"] = state["changes"]
        row.status, row.error = "complete", None
        row.extract_name, row.extract_bytes = path.name, state["file"]["bytes"]
        row.extract_vintage, row.extract_sequence = hdr.replication_timestamp, hdr.replication_sequence
        row.diff_sequence = row.diff_timestamp = None
        row.reader = READER_NAME
        row.started_at = datetime.fromisoformat(state["started_at"])
        row.finished_at = datetime.now(UTC)
        row.ingest_seconds = seconds
        row.machine_json = json.dumps(machine_kind(), sort_keys=True)
        row.counts_json = json.dumps(counts, sort_keys=True)
        row.blob_json = json.dumps(report.blob, sort_keys=True)
        row.border_json = json.dumps(facts, sort_keys=True)
        row.relation_id = facts["relation_id"]
        row.border_rings = rings
        if report.name:
            row.name = report.name
        check_what_others_count(s, alpha3)


def _record_failure(alpha3: str, state: dict[str, Any], said: str | None, *, useless: bool) -> None:
    """A first read that failed says so on its row; a country already read stays as it was. What was committed can be gone on from,
    unless the file is ``useless``: then a first read forgets its place, and a second one keeps it as the mark that it is half done."""
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    try:
        with store.lane_session("osm") as s:
            row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
            if row is not None and not state["renewal"]:
                row.status, row.error = "failed", said
                if useless:
                    row.blob_json = None
    except Exception as exc:  # noqa: BLE001 - the read's own failure is the one to raise
        log_failure(_LOG, f"the {alpha3} read's failure was not recorded", exc, level=logging.WARNING)


def watch_disk(stopping: Callable[[], bool], free: Callable[[], int]) -> tuple[Callable[[], bool], Callable[[], Exception]]:
    """``stopping`` that also stops when the disk is almost full, and what to raise after it did: :class:`DiskFull`, or the stop asked for."""
    full = False

    def check() -> bool:
        nonlocal full
        full = full or free() < KEEP_FREE
        return full or stopping()

    return check, lambda: DiskFull(DISK_FULL) if full else ReadStopped()


def free_where_the_map_is() -> int:
    """Free bytes on the disk that holds the map data."""
    from src.paths import data_dir

    return shutil.disk_usage(data_dir()).free


def _build_indexes(alpha3: str, report: IngestReport, stopping: Callable[[], bool], free: Callable[[], int]) -> None:
    """The indexes the search, the geocoder and the map read, as the cut and the daily update build them. Stopped or failed, the read
    stands and the indexes read as not built (``places.refresh_indexes`` builds what is missing)."""
    from src.osm.places import build_search_index
    from src.osm.places_summary import build_quietly
    from src.osm.view import build_view_index

    check, ending = watch_disk(stopping, free)
    for what, build in (("search_index", build_search_index), ("view_index", build_view_index)):
        try:
            setattr(report, what, build(alpha3, stopping=check))
        except LaneStopped:
            raise ending() from None
        except Exception as exc:  # noqa: BLE001 - the read is complete; only its index is missing
            log_failure(_LOG, f"the {alpha3} {what} was not built", exc, level=logging.WARNING)
    build_quietly(alpha3)
