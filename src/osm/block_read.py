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
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from operator import itemgetter
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import log_failure, record_text
from src.osm import pbf
from src.osm import tags as T
from src.osm.block_child import NODE, RELATION, STRUCTURAL, WAY
from src.osm.geometry import BorderError
from src.osm.ingest import TAG_COLUMNS, IngestReport, country_codes
from src.osm.lane_work import LaneStopped, lane_work
from src.osm.machine import machine_kind

_LOG = logging.getLogger("osm.block_read")
_CHILD_SCRIPT = str(Path(__file__).with_name("block_child.py"))

READER_NAME = "blocks"
SORTED = "Sort.Type_then_ID"
#: Where an unfinished read's state is kept, inside the country's ``blob_json``: written in the same transaction as the rows.
STATE_KEY = "read"
STATE_VERSION = 1
#: Compressed bytes in one piece. Small enough that a stop loses seconds, large enough that a continent is a few thousand commits.
PIECE_BYTES = 8 * 1024 * 1024
#: Private memory one reader may use (its mapped work files are the system's to keep or drop). It holds one piece's rows.
READER_MEMORY = 1024 * 1024 * 1024
#: What a reader is counted at when deciding how many to start.
READER_ROOM = 400 * 1024 * 1024
MAX_READERS = 3
#: Free disk below this stops the read, named, before the disk is full.
KEEP_FREE = 1024 * 1024 * 1024
COLUMNS: tuple[str, ...] = (*STRUCTURAL, *TAG_COLUMNS)
_ID, _KIND, _GEOM = (STRUCTURAL.index(c) for c in ("osm_id", "kind", "geom"))
_TYPES = "nwr"
#: Kinds a person may leave out of a country (the coordinator's ruling E of 2026-12-24); everything is kept unless they say so.
OPTIONAL_KINDS = ("building",)


class ReadStopped(Exception):  # noqa: N818 - an ending, not a fault
    """The read stopped at a safe point because it was asked to; it goes on from there."""


class ReadRefused(ValueError):
    """The read cannot start or go on; ``str(exc)`` is the sentence to show."""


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
            [interpreter, "-I", "-S", _CHILD_SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=_child_env(str(workdir)), cwd=str(workdir), close_fds=True, creationflags=flags, start_new_session=os.name != "nt",
        )
        self._child_job = child_job
        self._job = child_job.limit_child_memory(self._proc.pid, READER_MEMORY)
        with _LIVE_LOCK:
            _LIVE.add(self)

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
        while True:
            tag, size = struct.unpack(">cI", self._read(5))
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
        self._child_job.close(self._job)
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

    def __init__(self, n: int, workdir: Path, begin: dict[str, Any]) -> None:
        self.n = n
        self._idle: queue.SimpleQueue[Reader] = queue.SimpleQueue()
        self._all: list[Reader] = []
        self._exec = ThreadPoolExecutor(max_workers=n, thread_name_prefix="oo-map-read")
        try:
            for _ in range(n):
                r = Reader(workdir)
                self._all.append(r)
                r.ask({"op": "begin", **begin})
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
class _Work:
    """The four work files of one country, each a plain run of 8-byte entries appended piece by piece."""

    NAMES = {"ids": "nodes.ids", "positions": "nodes.pos", "kept_nodes": "kept-n.ids", "kept_ways": "kept-w.ids"}

    def __init__(self, folder: Path, alpha3: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.paths = {k: folder / f"{alpha3}-{n}" for k, n in self.NAMES.items()}
        self._open: dict[str, Any] = {}
        self.counts = dict.fromkeys(self.NAMES, 0)

    def start_at(self, counts: dict[str, int]) -> bool:
        """Cut each file back to the entries the last commit counted. False when one is shorter: it cannot be gone on from."""
        self.close()
        for k, p in self.paths.items():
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

    def close(self) -> None:
        for fh in self._open.values():
            with suppress(OSError):
                fh.close()
        self._open.clear()

    def remove(self) -> None:
        self.close()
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


def _rows_of(frames: list[tuple[bytes, bytes]]) -> list[list[Any]]:
    """The rows of one answer, each shape put back in its place. A row of another width is refused: it was not written by our reader."""
    rows: list[list[Any]] = []
    fresh: list[list[Any]] = []
    for tag, payload in frames:
        if tag == b"R":
            fresh = json.loads(payload)
            if any(len(r) != len(COLUMNS) for r in fresh):
                raise ReaderFailed("the map reader's answer does not have this table's columns")
        elif tag == b"G":
            at = 0
            for r in fresh:
                n = r[_GEOM]
                if n is not None:
                    r[_GEOM] = payload[at : at + n]
                    at += n
            if at != len(payload):
                raise ReaderFailed("the map reader's shapes do not match its rows")
            rows.extend(fresh)
            fresh = []
    return rows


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


def _insert(sql, rows: list[list[Any]]) -> int:
    """Insert rows, those another country holds left out, and answer how many went in. An object fills about ten of the table's 130 columns,
    so rows filling the same ones go in together, naming only those: binding 120 empty values a row took over half of a read's time."""
    alike: dict[tuple[int, ...], list[list[Any]]] = {}
    for r in rows:
        alike.setdefault(tuple([k for k, v in enumerate(r) if v is not None]), []).append(r)
    done = 0
    for filled, group in alike.items():
        names, marks = ", ".join([COLUMNS[k] for k in filled]), ", ".join("?" * len(filled))
        done += sql(
            f"INSERT OR IGNORE INTO osm_objects ({names}) VALUES ({marks})",  # noqa: S608  # nosec B608 # the table's own column names
            list(map(itemgetter(*filled), group)),
        ).rowcount
    return done


def _put(state: dict[str, Any], sql, kind: int, rows: list[list[Any]], alpha3: str) -> None:
    """Insert new rows; the ones another country holds are counted for it instead."""
    if not rows:
        return
    counts = state["counts"]
    for r in rows:
        counts[r[_KIND]] = counts.get(r[_KIND], 0) + 1
    if _insert(sql, rows) != len(rows):
        count_shared(sql, _TYPES[kind], {r[_ID]: r[_KIND] for r in rows}, alpha3, counts, state["shared"])


def count_shared(sql, osm_type: str, kinds: dict[int, str], alpha3: str, counts: dict[str, int], shared: dict[str, Any]) -> None:
    """Move the objects another country already holds from this country's ``counts`` to ``shared``. ``kinds`` is id to kind."""
    for oid, other in _shared_with_others(sql, osm_type, list(kinds), alpha3).items():
        counts[kinds[oid]] -= 1
        entry = shared.setdefault(other, {"n": 0, "w": 0, "r": []})
        if osm_type == "r":
            entry["r"].append(oid)
        else:
            entry[osm_type] += 1


def _drop(sql, ids: list[int]) -> None:
    """Delete objects by row id, with their boxes on the map."""
    if not ids:
        return
    values = [(i,) for i in ids]
    if sql("SELECT 1 FROM sqlite_master WHERE name = 'osm_rtree'").first():
        sql("DELETE FROM osm_rtree WHERE id = ?", values)
    sql("DELETE FROM osm_objects WHERE id = ?", values)


def _renew(state: dict[str, Any], sql, kind: int, rows: list[list[Any]], alpha3: str, last: int | None) -> None:
    """Bring the stored objects of one stretch of ids (above the last piece's, up to ``last``; None = to the end) to this file's rows."""
    osm_type = _TYPES[kind]
    after = state["compared"][osm_type]
    if last is None:
        where, args = "osm_id > ?", (after,)
    else:
        where, args = "osm_id > ? AND osm_id <= ?", (after, last)  # type: ignore[assignment]
    if after is None:
        where, args = ("1 = 1", ()) if last is None else ("osm_id <= ?", (last,))  # type: ignore[assignment]
    stored = {
        r[1 + _ID]: r
        for r in sql(
            f"SELECT id, {_COLS} FROM osm_objects WHERE osm_type = ? AND {where} AND country_alpha3 = ?",  # noqa: S608  # nosec B608 # literals and column names
            (osm_type, *args, alpha3),
        )
    }
    changes = state["changes"]
    held = state["held"]  # what each kind gains or loses here, so the country's own counts stay true while the read runs (a backup compares them)
    new: list[list[Any]] = []
    changed: list[tuple[Any, ...]] = []
    for row in rows:
        old = stored.pop(row[_ID], None)
        if old is None:
            new.append(row)
            continue
        state["counts"][row[_KIND]] = state["counts"].get(row[_KIND], 0) + 1
        if tuple(old[1:]) != tuple(row):
            changed.append((*row, old[0]))
            held[old[1 + _KIND]] = held.get(old[1 + _KIND], 0) - 1
            held[row[_KIND]] = held.get(row[_KIND], 0) + 1
    if changed:
        sql(_UPDATE, changed)
    gone = [r[0] for r in stored.values()]
    if gone:
        # The indexes still answer from the old rows while this read runs, and SQLite gives the highest row's id to the next insert
        # once that row is deleted. So the highest one is kept until ``_finish``, and no index row ever points at another object.
        top = sql("SELECT max(id) FROM osm_objects").scalar()
        if top in gone:
            state["delete_last"].append(top)
        for r in stored.values():
            if r[0] != top:
                held[r[1 + _KIND]] = held.get(r[1 + _KIND], 0) - 1
        _drop(sql, [i for i in gone if i != top])
    before = {k: state["counts"].get(k, 0) for k in T.KINDS}
    _put(state, sql, kind, new, alpha3)
    for k, n in before.items():
        added = state["counts"].get(k, 0) - n
        changes["appeared"] += added
        held[k] = held.get(k, 0) + added
    changes["changed"] += len(changed)
    changes["gone"] += len(gone)
    if last is not None:
        state["compared"][osm_type] = last


# --------------------------------------------------------------------------- #
#  the state of an unfinished read
# --------------------------------------------------------------------------- #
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
    _Work(data_dir() / "osm_work", alpha3).remove()


def clear(alpha3: str, *, stopping: Callable[[], bool] = lambda: False) -> int:
    """Remove a first read that did not finish: its objects, its row and its work files. Returns how many objects went.

    Refused for a country that is complete: removing one is another act, with its own consequences. An object another country counted as
    held here (``shared``) goes with it, so that country's row says how many it now misses, and reading it again brings them back."""
    from src.osm.ingest import _clear_derived
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    with lane_work(), store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        if row is None:
            return 0
        if row.status == "complete":
            raise ReadRefused("this country is read; only a read that did not finish can be removed here")
        _clear_derived(s, alpha3)
        for other in s.query(OsmCountry).filter(OsmCountry.alpha3 != alpha3):
            counts = _loads(other.counts_json)
            lost = (counts.get("shared") or {}).pop(alpha3, None)
            if lost is not None:
                counts["missing"] = counts.get("missing", 0) + lost["n"] + lost["w"] + len(lost["r"])
                other.counts_json = json.dumps(counts, sort_keys=True)
    removed = 0
    while True:
        if stopping():
            raise ReadStopped
        with lane_work(), store.lane_session("osm") as s:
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


def _pieces(spans: array, first: int, last: int, start_at: int):
    """``(start, end)`` offsets of the pieces from blob ``first`` to ``last``, from the byte ``start_at`` on."""
    start = end = None
    for i in range(first, last):
        a, b = spans[2 * i], spans[2 * i + 1]
        if a < start_at:
            continue
        if start is None:
            start = a
        end = b
        if end - start >= PIECE_BYTES:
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
) -> IngestReport:
    """Read ``country`` out of ``extract_path`` into ``osm.db``, or go on with a read of the same file that stopped.

    ``on_progress(phase, done, total, kept)``: ``look`` (finding the pieces), ``read`` (bytes of the file gone through) and
    ``index``. Raises :class:`ReadStopped` when ``stopping`` says so: everything committed stays, and the next call goes on.
    A read of a country already complete compares and keeps it readable; a first read shows nothing until it ends.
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
    work = _Work(work_dir, alpha3)
    t0 = time.monotonic()

    def tell(phase: str, done: int, total: int, kept: int = 0) -> None:
        if on_progress is not None:
            on_progress(phase, done, total, kept)

    store.create_lane("osm")
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        state = unfinished(row) if row is not None else None
        renewal = row is not None and row.status == "complete"
        if state is not None and (state["file"] != file or state["leave_out"] != out_kinds or bool(state["renewal"]) != renewal):
            state = None  # another file, or another choice: what was read of the old one is not a beginning of this one
        if state is not None and not work.start_at(state["work"]):
            state = None
        if state is None:
            work.start_at({})
            state = {
                "v": STATE_VERSION, "file": file, "leave_out": out_kinds, "renewal": renewal, "border": None, "at": 0, "kind": NODE,
                "work": dict(work.counts), "counts": dict.fromkeys(T.KINDS, 0), "shared": {}, "seconds": 0.0, "last_id": None,
                "compared": {"n": None, "w": None, "r": None}, "changes": {"appeared": 0, "changed": 0, "gone": 0}, "delete_last": [], "held": {},
                "started_at": datetime.now(UTC).isoformat(),
            }
        fresh = state["border"] is None
    before = float(state["seconds"])

    def spent() -> float:
        return round(before + time.monotonic() - t0, 3)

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
        with lane_work(), store.lane_session("osm") as s:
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
                for a, b in _pieces(spans, ends[kind], ends[kind + 1], state["at"])
            ]
            if requests:
                pool = _Pool(min(n, len(requests)), work_dir, {
                    "path": str(path), "alpha3": alpha3, "leave_out": out_kinds, "rings_hex": facts["rings_hex"],
                    "relation_id": facts["relation_id"], "tag_columns": list(TAG_COLUMNS), "work": work.config(),
                })
                for req, frames in pool.answers(requests, stopping):
                    if free_disk(work_dir) < KEEP_FREE:
                        raise DiskFull("the disk is almost full; free some space, then continue")
                    _commit_piece(state, kind, req["end"], frames, alpha3, work, save)
                    tell("read", req["end"], file["bytes"], sum(state["counts"].get(k, 0) for k in T.KINDS))
            # The kind is finished: in a second read, what is stored past the last id of this file is gone.
            with lane_work(), store.lane_session("osm") as s:
                if state["renewal"]:
                    _renew(state, runner(s), kind, [], alpha3, None)
                state["kind"], state["last_id"] = kind + 1, None
                save(s.query(OsmCountry).filter_by(alpha3=alpha3).one())
        _finish(state, alpha3, path, hdr, rings, report, spent())
    except ReadStopped:
        raise
    except Exception as exc:
        report.status, report.error = "failed", record_text(exc, typed=True)
        _LOG.warning("reading %s out of %s stopped: %s", alpha3, path.name, report.error)
        _record_failure(alpha3, state, report.error)
        raise
    finally:
        if pool is not None:
            pool.close()
        work.close()
    work.remove()
    tell("index", file["bytes"], file["bytes"], sum(state["counts"].get(k, 0) for k in T.KINDS))
    _build_indexes(alpha3, report, stopping)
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


def _commit_piece(state: dict[str, Any], kind: int, end: int, frames, alpha3: str, work: _Work, save) -> None:
    """The work files first, then the rows, the counts and the place reached, in one transaction."""
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    rows = _rows_of(frames)
    said = json.loads(frames[-1][1])
    first, last = said["first"], said["last"]
    if first is not None and state["last_id"] is not None and first <= state["last_id"]:
        raise NotInOrder("this file does not list its objects by ascending id")
    kept = array("q", (r[_ID] for r in rows))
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
    with lane_work(), store.lane_session("osm") as s:
        sql = runner(s)
        if state["renewal"]:
            if last is not None:
                _renew(state, sql, kind, rows, alpha3, last)
        else:
            _put(state, sql, kind, rows, alpha3)
        for k, v in said["counts"].items():
            if k not in T.KINDS:
                state["counts"][k] = state["counts"].get(k, 0) + v
        state["at"], state["kind"], state["work"] = end, kind, dict(work.counts)
        if last is not None:
            state["last_id"] = last
        save(s.query(OsmCountry).filter_by(alpha3=alpha3).one())


def _finish(state: dict[str, Any], alpha3: str, path: Path, hdr, rings: bytes, report: IngestReport, seconds: float) -> None:
    from src.osm.ingest import _country_name
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    counts: dict[str, Any] = {k: v for k, v in state["counts"].items() if k != "extended_bytes"}
    if state["shared"]:
        counts["shared"] = state["shared"]
    if state["leave_out"]:
        counts["left_out_kinds"] = state["leave_out"]
    facts = {k: v for k, v in state["border"].items() if k != "rings_hex"}
    report.counts, report.border, report.status, report.seconds = counts, facts, "complete", seconds
    report.blob = {"objects": sum(counts.get(k, 0) for k in T.KINDS), "extended_bytes": state["counts"].get("extended_bytes", 0)}
    if state["renewal"]:
        report.blob["changes"] = state["changes"]
    report.name = _country_name(facts["relation_id"])
    with lane_work(), store.lane_session("osm") as s:
        _drop(runner(s), state["delete_last"])
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one()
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


def _record_failure(alpha3: str, state: dict[str, Any], error: str | None) -> None:
    """A first read that failed says so on its row; a country already read stays as it was. What was committed can be gone on from."""
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    try:
        with store.lane_session("osm") as s:
            row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
            if row is not None and not state["renewal"]:
                row.status, row.error = "failed", error
    except Exception as exc:  # noqa: BLE001 - the read's own failure is the one to raise
        log_failure(_LOG, f"the {alpha3} read's failure was not recorded", exc, level=logging.WARNING)


def _build_indexes(alpha3: str, report: IngestReport, stopping: Callable[[], bool]) -> None:
    """The indexes the search, the geocoder and the map read, as the cut and the daily update build them. Stopped or failed, the read
    stands and the indexes read as not built (``places.refresh_indexes`` builds what is missing)."""
    from src.osm.places import build_search_index
    from src.osm.places_summary import build_quietly
    from src.osm.view import build_view_index

    for what, build in (("search_index", build_search_index), ("view_index", build_view_index)):
        try:
            setattr(report, what, build(alpha3, stopping=stopping))
        except LaneStopped:
            raise ReadStopped from None
        except Exception as exc:  # noqa: BLE001 - the read is complete; only its index is missing
            log_failure(_LOG, f"the {alpha3} {what} was not built", exc, level=logging.WARNING)
    build_quietly(alpha3)
