"""Row 1365: reading a downloaded extract into the map data, as a job a person starts, watches and stops.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

TWO WAYS IN, NOTHING ELSE (the coordinator's ruling A of 2026-12-24). "Read into the map" reads a file that is already on this
computer. "Download and read" is the existing download, behind the one online consent, with the wish to read it noted beside it:
the read starts when that download finishes. Nothing starts at app start, and nothing here touches the network.

ONE COUNTRY AT A TIME, in the order asked. The piece-by-piece reader (``src/osm/block_read.py``) does the work and keeps its place in
``osm.db``, so nothing of the job is persisted here: after a stop or a restart the country's own row says how far it got, and asking
again goes on from there.

AN IMPORT GOES FIRST (row 1110). The job pauses at its next safe point, a few seconds away, and goes on when the import ends.

A DAILY UPDATE AND A READ OF THE SAME COUNTRY never run together: each refuses, or waits for, the other. Of two countries they may;
every long write takes its turn (``src/osm/lane_work.py``).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.jobs.background import BackgroundJob, JobContext, StartHeldForRestore, register_job
from src.monitoring.secret_scrub import log_failure
from src.osm.lane_work import is_waiting

_LOG = logging.getLogger(__name__)

KIND = "osm-read"
LABEL = "Reading map data"

#: The sentences the page shows, each a locale key (x12). The specific words of a failure are in the log, never here.
OUTCOME_SENTENCES = {
    "read": "The country has been read into the map.",
    "removed": "The unfinished read was removed.",
    "stopped": "Stopped. What was read is kept; the next reading goes on from there.",
    "clear-stopped": "Stopped before everything was removed. Press \"Remove what was read\" again to finish.",
    "disk-full": "Stopped: the disk is almost full. Free some space, then continue.",
    "not-in-order": "This file does not list its objects in the usual order, so the app cannot read it.",
    "not-in-file": "The downloaded file does not hold this country.",
    "file-damaged": "The downloaded file is damaged or incomplete. Delete it, download it again, then read it.",
    "file-changed": "The downloaded file changed while it was being read. Read it again.",
    "failed": "Reading failed. What was read before is unchanged; try again.",
}
REFUSALS = {
    "no-file": "No finished download on this computer holds this country yet.",
    "updating": "This country is being updated with the daily files. Read it when that has ended.",
    "older": "The map data already stands at a later date than this file. Download the file again to read a newer one.",
    "reading": "This country is being read from its file. Update it when that has ended.",
    "no-room": "There is not enough free disk to read this country. Free some space, then read it.",
    "tracked": "This country holds recorded changes, so it is not removed here. Read it again to finish it.",
    "ready": "The search and the map of this country are ready.",
    "nothing": "There is nothing unfinished to remove for this country.",
}


class ReadNotStarted(Exception):  # noqa: N818 - a refusal, named by its reason
    """Refused before any job existed. ``kind`` is a key of :data:`REFUSALS` or :data:`OUTCOME_SENTENCES`; ``str(exc)`` its sentence."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(REFUSALS.get(kind) or OUTCOME_SENTENCES[kind])


_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_QUEUE: list[str] = []
#: Countries whose running read was asked to stop, by the person, on its own button.
_STOP: set[str] = set()
#: True while the worker may still take another country from the queue.
_ACTIVE = False


def _now() -> str:
    return datetime.now(UTC).isoformat()


# --------------------------------------------------------------------------- #
#  the file
# --------------------------------------------------------------------------- #
def extract_on_disk(alpha2: str) -> tuple[str, Path] | None:
    """``(region code, file)`` of the finished download that holds the country, or None."""
    from src.geo.osm_downloads import get_manager
    from src.osm.picker import extract_for

    code, _reason = extract_for(alpha2)
    if code is None:
        return None
    for entry in get_manager().list():
        if entry.get("key") == code and entry.get("status") == "done":
            path = Path(entry.get("dest") or "")
            return (code, path) if path.is_file() else None
    return None


# --------------------------------------------------------------------------- #
#  the choices, kept in the settings
# --------------------------------------------------------------------------- #
def _in_list(setting: str, cc: str) -> bool:
    from src.config.app_settings import osm_countries_in

    return cc in osm_countries_in(setting)


def _set_in_list(setting: str, cc: str, on: bool) -> None:
    from src.config.app_settings import set_osm_country

    set_osm_country(setting, cc, on)


def buildings_wanted(cc: str) -> bool:
    """The tick beside a country: on unless the person took it off (Q809, the coordinator's ruling E)."""
    return not _in_list("osm_no_buildings", cc)


def set_buildings(cc: str, on: bool) -> None:
    _set_in_list("osm_no_buildings", cc, not on)


def waits_for_download(cc: str) -> bool:
    return _in_list("osm_read_after_download", cc)


def drop_wishes(gone) -> None:
    """End the wish to read after a download for every waiting country ``gone`` says yes to: its download was deleted, or it was taken off
    the list. Never raises: what was asked for is done either way, and a wish left over is ended when the country is next read."""
    from src.config.app_settings import load_settings

    try:
        for cc in list(load_settings().osm_read_after_download or []):
            if gone(cc):
                _set_in_list("osm_read_after_download", cc, False)
    except Exception as exc:  # noqa: BLE001 - see above
        log_failure(_LOG, "osm: a wish to read after a download could not be ended", exc, level=logging.WARNING)


# --------------------------------------------------------------------------- #
#  asking
# --------------------------------------------------------------------------- #
def is_reading(alpha3: str) -> bool:
    """A read of this country is queued or running."""
    with _LOCK:
        job = _JOBS.get(alpha3)
        return job is not None and job["state"] in ("queued", "running")


def _being_updated(alpha3: str) -> bool:
    from src.osm.update_job import jobs

    return any(j["alpha3"] == alpha3 and j["state"] in ("queued", "running") and not j.get("held_by") for j in jobs())


def request_read(country: str, *, buildings: bool | None = None) -> dict[str, Any]:
    """Read ``country`` from the extract already on this computer, or go on with a read that stopped. Returns the job's record.

    Raises :class:`ReadNotStarted` with the reason, or ``ValueError`` for a code that names no country."""
    from src.osm import block_read, pbf
    from src.osm.ingest import country_codes

    alpha2, alpha3 = country_codes(country)
    cc = alpha2.lower()
    if is_reading(alpha3):
        return _already(alpha3)
    found = extract_on_disk(cc)
    if found is None:
        raise ReadNotStarted("no-file")
    if _being_updated(alpha3):
        raise ReadNotStarted("updating")
    if buildings is not None:
        set_buildings(cc, buildings)
    leave_out = _choice_begun(alpha3)
    if leave_out is None:
        leave_out = () if buildings_wanted(cc) else ("building",)
    if not _has_room(cc, alpha3, found[1], leave_out):
        raise ReadNotStarted("no-room")
    try:
        if found[1].stat().st_size == 0:
            raise ReadNotStarted("file-damaged")
        if not block_read.can_read(found[1]):
            raise ReadNotStarted("not-in-order")
        if _file_is_older(alpha3, pbf.read_header(found[1]).replication_sequence):
            raise ReadNotStarted("older")
    except (pbf.PbfError, OSError):
        raise ReadNotStarted("file-damaged") from None
    _set_in_list("osm_read_after_download", cc, False)
    return _enqueue(alpha2, alpha3, "read", path=found[1], leave_out=leave_out)


def request_after_download(country: str, *, buildings: bool | None = None) -> dict[str, Any]:
    """Note that ``country`` is to be read when its download finishes; read it now when that download is already here."""
    from src.osm.ingest import country_codes

    alpha2, _alpha3 = country_codes(country)
    cc = alpha2.lower()
    if buildings is not None:
        set_buildings(cc, buildings)
    _set_in_list("osm_read_after_download", cc, True)
    # After the note: a download that ends between the two finds the note, or is found here.
    if extract_on_disk(cc) is not None:
        try:
            return request_read(country)
        except ReadNotStarted:
            _set_in_list("osm_read_after_download", cc, False)  # refused and said: it must not start by itself some later day
            raise
    return {"alpha2": alpha2, "state": "waiting", "started": False}


def _already(alpha3: str) -> dict[str, Any]:
    """A press on a country already waiting or running: nothing new, but a worker that could not start is tried again."""
    with _LOCK:
        cc = _JOBS[alpha3]["alpha2"].lower() if _JOBS[alpha3]["what"] == "read" else None
    if cc is not None and waits_for_download(cc) and extract_on_disk(cc) is not None:
        _set_in_list("osm_read_after_download", cc, False)  # this read is what was asked for: no later download starts another
    start_if_needed()
    return {**_public(alpha3), "started": False}


def _choice_begun(alpha3: str) -> tuple[str, ...] | None:
    """The kinds an unfinished read leaves out: going on with it keeps them, whatever the tick says now (another choice would mean
    starting again). None when no read is unfinished."""
    from src.osm import block_read
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    if not store.lane_exists("osm"):
        return None
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        state = block_read.unfinished(row) if row is not None else None
        return None if state is None else tuple(state["leave_out"])


def _has_room(cc: str, alpha3: str, path: Path, leave_out: tuple[str, ...]) -> bool:
    """False when the disk cannot hold what a first read is estimated to need. A country begun or read already holds most of it, so only
    the floor that stops a running read counts for it; so does a country with no estimate."""
    from src.osm import block_read, read_cost
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    held = None
    if store.lane_exists("osm"):
        with store.lane_session("osm") as s:
            held = s.query(OsmCountry.status).filter_by(alpha3=alpha3).scalar()
    try:
        est = None if held is not None else read_cost.estimate(cc, path.stat().st_size, readers=1, speed=None, leave_out=leave_out)
        return block_read.free_where_the_map_is() >= block_read.KEEP_FREE + (est["disk_bytes"] if est else 0)
    except OSError:
        return True  # neither size can be asked: the read's own checks say what is wrong


def request_indexes(country: str) -> dict[str, Any]:
    """Build the search and the map of a country that is read and whose indexes are not (a stop, or a full disk, while they were built).
    The extract is not needed, so it may be gone."""
    from src.osm.completeness import countries
    from src.osm.ingest import country_codes

    alpha2, alpha3 = country_codes(country)
    if is_reading(alpha3):
        return _already(alpha3)
    if not any(c["alpha3"] == alpha3 and c["indexes_missing"] for c in countries()):
        raise ReadNotStarted("ready")
    if _being_updated(alpha3):
        raise ReadNotStarted("updating")
    return _enqueue(alpha2, alpha3, "index")


def request_clear(country: str) -> dict[str, Any]:
    """Remove a first read that did not finish: its rows and its work files. A country already read is not touched, nor is one that holds
    changes on record: those are not found again by reading a file."""
    from src.osm.block_read import tracked
    from src.osm.ingest import country_codes
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    alpha2, alpha3 = country_codes(country)
    if is_reading(alpha3):
        return _already(alpha3)
    status = None
    if store.lane_exists("osm"):
        with store.lane_session("osm") as s:
            status = s.query(OsmCountry.status).filter_by(alpha3=alpha3).scalar()
            if status not in (None, "complete") and tracked(s, alpha3):
                raise ReadNotStarted("tracked")
    if status is None or status == "complete":
        raise ReadNotStarted("nothing")
    return _enqueue(alpha2, alpha3, "clear")


def stop(country: str) -> bool:
    """The Stop button: a queued read leaves the queue, a running one stops at its next safe point. Also forgets a read still waiting for
    its download. False when there was nothing to stop."""
    from src.osm.ingest import country_codes

    alpha2, alpha3 = country_codes(country)
    waited = waits_for_download(alpha2.lower())
    _set_in_list("osm_read_after_download", alpha2.lower(), False)
    with _LOCK:
        job = _JOBS.get(alpha3)
        if job is None or job["state"] not in ("queued", "running"):
            return waited
        if job["state"] == "queued":
            _QUEUE.remove(alpha3)
            job.update(state="done", outcome="stopped", finished_at=_now())
        else:
            _STOP.add(alpha3)
            job["stopping"] = True
        return True


def _read_if_it_waited(cc: str) -> None:
    """Another job of this country ran while its download ended, so the read asked for with it starts now. Never raises."""
    try:
        if waits_for_download(cc) and extract_on_disk(cc) is not None:
            request_read(cc)
    except ReadNotStarted as exc:
        _note_refusal(cc, exc.kind)
    except Exception as exc:  # noqa: BLE001 - the job that has just ended is not this one's to fail
        _note_refusal(cc, "failed")
        log_failure(_LOG, f"osm: {cc.upper()} could not be read after its download", exc, level=logging.WARNING)


def note_download_done(code: str) -> list[str]:
    """A download finished: read the countries it holds that a person asked to have read after it, and no others. Never raises."""
    from src.config.app_settings import load_settings
    from src.osm.picker import extract_for

    started = []
    try:
        waiting = [cc for cc in load_settings().osm_read_after_download or [] if extract_for(cc)[0] == code]
    except Exception as exc:  # noqa: BLE001 - the download is done either way; the button is still there
        log_failure(_LOG, "osm: the countries waiting for a download could not be read", exc, level=logging.WARNING)
        return []
    for cc in waiting:
        try:
            request_read(cc)
            started.append(cc)
        except ReadNotStarted as exc:
            log_failure(_LOG, f"osm: {cc.upper()} was not read after its download", exc, level=logging.INFO)
            _note_refusal(cc, exc.kind)
        except Exception as exc:  # noqa: BLE001 - one country must not keep the others from starting
            _note_refusal(cc, "failed")
            log_failure(_LOG, f"osm: {cc.upper()} could not be read after its download", exc, level=logging.WARNING)
    return started


def _note_refusal(cc: str, kind: str) -> None:
    """The read asked for with a download did not start: the wish ends, and the page says why where the button is."""
    from src.osm.ingest import country_codes

    alpha2, alpha3 = country_codes(cc)
    _set_in_list("osm_read_after_download", cc, False)
    with _LOCK:
        if (_JOBS.get(alpha3) or {}).get("state") not in ("queued", "running"):
            now = _now()
            _JOBS[alpha3] = {
                "alpha2": alpha2, "alpha3": alpha3, "what": "read", "state": "done", "queued_at": now, "started_at": None,
                "finished_at": now, "phase": None, "done": 0, "total": None, "kept": 0, "outcome": kind, "_args": {},
            }


def _file_is_older(alpha3: str, sequence: int | None) -> bool:
    """The country already stands later than the file, so reading it would take the map back in time: refused, whatever else would change."""
    from src.osm import block_read
    from src.osm.lane_models import OsmCountry
    from src.versioned import store

    if sequence is None or not store.lane_exists("osm"):
        return False
    with store.lane_session("osm") as s:
        row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
        if row is None or row.status != "complete" or block_read.unfinished(row) is not None:
            return False
        stands = row.diff_sequence if row.diff_sequence is not None else row.extract_sequence
        return stands is not None and sequence < stands


# --------------------------------------------------------------------------- #
#  the queue and the worker
# --------------------------------------------------------------------------- #
def _enqueue(alpha2: str, alpha3: str, what: str, **args: Any) -> dict[str, Any]:
    with _LOCK:
        job = _JOBS.get(alpha3)
        if job is None or job["state"] not in ("queued", "running"):
            _STOP.discard(alpha3)
            _JOBS[alpha3] = {
                "alpha2": alpha2, "alpha3": alpha3, "what": what, "state": "queued", "queued_at": _now(), "started_at": None,
                "finished_at": None, "phase": None, "done": 0, "total": None, "kept": 0, "outcome": None, "_args": args,
            }
            _QUEUE.append(alpha3)
    if not start_if_needed():
        with _LOCK:  # no worker could be started: said, and the button is there again
            if alpha3 in _QUEUE:
                _QUEUE.remove(alpha3)
                _JOBS[alpha3].update(state="done", outcome="failed", finished_at=_now())
    return {**_public(alpha3), "started": True}


def start_if_needed() -> bool:
    """Start the worker when a country waits and none is running. True when it runs or will: an import holds it until it ends."""
    from src.jobs.background import get_job

    for _ in range(3):
        with _LOCK:
            if not _QUEUE:
                return False
            if _ACTIVE:
                return True
        job = get_job(KIND)
        assert job is not None
        try:
            job.start()
            return True
        except StartHeldForRestore:
            return True
        except RuntimeError:
            job.join(5)  # the last run took its last look at the queue just before this country came: it is ending
    return False


def _worker(ctx: JobContext) -> dict[str, int]:
    global _ACTIVE
    ended = 0
    with _LOCK:
        _ACTIVE = True
    try:
        while True:
            with _LOCK:
                if ctx.stopping or not _QUEUE:
                    _ACTIVE = False
                    if ctx.stopping and not ctx.pausing_for_import:
                        # The task manager's Cancel, or the app is closing: the whole queue ends; each country keeps its place.
                        for a in _QUEUE:
                            _JOBS[a].update(state="done", outcome="stopped", finished_at=_now())
                        _QUEUE.clear()
                    return {"countries": ended}
                alpha3 = _QUEUE.pop(0)
                job = _JOBS[alpha3]
                job.update(state="running", started_at=_now(), _thread=threading.get_ident())
            outcome = "failed"
            try:
                outcome = _one(ctx, job)
            finally:
                with _LOCK:
                    asked = alpha3 in _STOP
                    _STOP.discard(alpha3)
                    job["stopping"] = False
                    cancelled = ctx.stopping and not ctx.pausing_for_import
                    # Decided by why it stopped, seen when it did: an import can have withdrawn its request by now, and the read goes on.
                    if outcome in ("stopped", "clear-stopped") and (job.pop("_for_import", False) or ctx.pausing_for_import) and not asked and not cancelled:
                        job.update(state="queued", phase=None)
                        _QUEUE.insert(0, alpha3)
                    else:
                        job.update(state="done", outcome=outcome, phase=None, finished_at=_now())
                        ended += 1
            if job["what"] != "read" and outcome in ("read", "removed"):
                _read_if_it_waited(job["alpha2"].lower())
    finally:
        with _LOCK:
            _ACTIVE = False


def _one(ctx: JobContext, job: dict[str, Any]) -> str:
    """One country, to its end or its stop. Returns a key of :data:`OUTCOME_SENTENCES`."""
    from src.osm import block_read, pbf
    from src.osm.geometry import BorderError
    from src.osm.lane_work import LaneStopped

    alpha3 = job["alpha3"]

    def stopping() -> bool:
        if ctx.pausing_for_import:
            job["_for_import"] = True
        return ctx.stopping or alpha3 in _STOP

    def progress(phase: str, done: int, total: int, kept: int) -> None:
        with _LOCK:
            job.update(phase=phase, done=done, total=total, kept=kept)
        ctx.set_progress(done=done, total=total)

    try:
        while _being_updated(alpha3):  # asked for between this read's own check and now
            if stopping():
                return "stopped"
            time.sleep(0.5)
        if job["what"] == "clear":
            with _LOCK:
                job["phase"] = "clear"
            block_read.clear(alpha3, stopping=stopping)
            return "removed"
        if job["what"] == "index":
            _build_missing_indexes(stopping, progress)
            return "read"
        _read(job, stopping, progress)
        return "read"
    except (block_read.ReadStopped, LaneStopped):
        return "clear-stopped" if job["what"] == "clear" else "stopped"
    except block_read.DiskFull:
        return "disk-full"
    except block_read.FileChanged:
        return "file-changed"
    except block_read.NotInOrder:
        return "not-in-order"
    except BorderError as exc:
        log_failure(_LOG, f"osm: {alpha3} is not in the file", exc, level=logging.INFO)
        return "not-in-file"
    except pbf.PbfError as exc:
        log_failure(_LOG, f"osm: the file {alpha3} was read from is damaged", exc, level=logging.WARNING)
        return "file-damaged"
    except Exception as exc:  # noqa: BLE001 - one country's failure must not end the queue; the row and the log say what it was
        log_failure(_LOG, f"osm: reading {alpha3} failed", exc, level=logging.WARNING)
        return "failed"


def _build_missing_indexes(stopping, progress) -> None:
    from src.osm import block_read
    from src.osm.lane_work import LaneStopped
    from src.osm.places import refresh_indexes

    progress("index", 0, 0, 0)
    check, ending = block_read.watch_disk(stopping, block_read.free_where_the_map_is)
    try:
        refresh_indexes(stopping=check)
    except LaneStopped:
        raise ending() from None


def _read(job: dict[str, Any], stopping, progress) -> None:
    from src.osm import apply, block_read, pbf
    from src.osm.lane_models import OsmCountry
    from src.paths import data_dir
    from src.versioned import store

    alpha3, path = job["alpha3"], job["_args"]["path"]
    leave_out = tuple(job["_args"]["leave_out"])
    sequence = pbf.read_header(path).replication_sequence
    stands: tuple[int | None, bool, bool] | None = None
    if store.lane_exists("osm"):
        with store.lane_session("osm") as s:
            row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
            if row is not None and row.status == "complete":
                same = (
                    row.extract_name == path.name and row.extract_sequence == sequence and row.extract_bytes == path.stat().st_size
                    and row.diff_sequence is None and block_read.left_out(row) == leave_out and block_read.unfinished(row) is None
                    and block_read.missing(row) == 0
                )
                position = row.diff_sequence if row.diff_sequence is not None else row.extract_sequence
                stands = (position, same, row.finished_at is not None)

    def cut(on_complete=None):
        return block_read.read_country(
            path, alpha3, leave_out=leave_out, stopping=stopping, on_progress=progress, on_complete=on_complete
        )

    if stands is not None and stands[1]:
        # Read already, whole: only the indexes can be missing (the read was stopped while it built them), or its work files be left over.
        block_read.Work(data_dir() / "osm_work", alpha3).remove()
        _build_missing_indexes(stopping, progress)
    elif stands is not None and stands[0] is not None and sequence is not None and sequence > stands[0]:
        # The days between were not seen as changes, and that is published with the cut (row 783).
        apply.rebaseline(alpha3, path, reason="newer_extract", cut=cut)
    else:
        cut()


# --------------------------------------------------------------------------- #
#  what the page reads
# --------------------------------------------------------------------------- #
def _public(alpha3: str) -> dict[str, Any]:
    with _LOCK:
        job = dict(_JOBS[alpha3])
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    if out["state"] == "running" and is_waiting(job.get("_thread")):
        out["phase"] = "waiting"  # for another job's work on the map data to end
    if out["outcome"]:
        out["sentence"] = OUTCOME_SENTENCES.get(out["outcome"]) or REFUSALS[out["outcome"]]
    if out["phase"] == "read" and out["total"]:
        out["percent"] = round(100.0 * out["done"] / out["total"], 1)
    return out


def jobs() -> list[dict[str, Any]]:
    """Every record: the running one, the waiting ones in order, then the ended ones, newest first."""
    with _LOCK:
        order = {a: i for i, a in enumerate(_QUEUE)}
        names = sorted(
            _JOBS, key=lambda a: (0, 0) if _JOBS[a]["state"] == "running" else (1, order.get(a, 0)) if a in order else (2, 0)
        )
    out = [_public(a) for a in names]
    live = [r for r in out if r["state"] != "done"]
    return live + sorted((r for r in out if r["state"] == "done"), key=lambda r: r["finished_at"] or "", reverse=True)


def readers_here() -> int:
    """How many reader processes a read would use on this machine now."""
    from src.osm.block_read import readers_for
    from src.osm.reader import memory_room

    return readers_for(memory_room()["room_bytes"], os.cpu_count())


register_job(
    BackgroundJob(KIND, LABEL, _worker, cancellable=True, resume_after_import=start_if_needed)
)


def _reset_for_tests() -> None:
    global _ACTIVE
    with _LOCK:
        _JOBS.clear()
        _QUEUE.clear()
        _STOP.clear()
        _ACTIVE = False
