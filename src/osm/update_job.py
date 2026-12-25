"""The OSM lane's daily-update job: the one place a person's "update this country" becomes a run of :func:`src.osm.apply.update_country`
(v0.6.0 B1, S06-01 S1, the job and consent layer).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT THIS DOES THAT NOTHING ELSE DOES: it starts a fetch from the replication mirror. Everything under ``src/osm`` that reads the lane makes no
request; this module is the single entry, and it is gated three ways before a thread starts:

* the CONSENT: the caller says it went through the one online consent (``consent=True``), the same shape as the OpenTimestamps anchor
  (UI invariant #14f): a caller that never went through the page gets the same refusal as the page would;
* the KILL SWITCH: engaged means a named refusal, never a job that starts and then "fails";
* the COUNTRY: ``update_country`` itself refuses a country with no finished cut, no replication position or no kept border, by name.

One worker runs one country at a time (the lane has one writer); the others wait in order and show as queued. A job's record stays after it
ends so the task manager can say how it ended; starting the country again replaces it. Nothing is persisted: after a restart there is no job
to resume, and the country's own position (written in the same transaction as the objects) is where the next run starts.

Progress is real: files applied of files owed, counted by ``update_country`` after each file. There is no rate, no ETA and no percentage of
bytes (the size of a change file is read when it is fetched, not before), and the run has no bandwidth cap (invariant #20: the S04-13
per-process budget is the one rate authority).

THE RE-BASELINE (row 783, the 0.6 gate row B clause «re-baseline from a fresh extract and say so»): when the daily files no longer reach
back (``update_country`` ends ``rebaseline_needed``), the job looks for the country's extract among the map downloads (the file the person
downloaded again under the online consent, finished, under the cut's own region name) and, when there is one, calls
:func:`src.osm.apply.rebaseline` with it. That is LOCAL work, no request: the extract is already on disk, and this module never starts a
download of one. The cut publishes the days between as a ``retention`` gap, which is what the map's trends lead reads as «the mirror no
longer held the change files, so the country was cut again»; the job ends ``rebaselined`` and its sentence says the same. No finished
download, or one that :func:`rebaseline` refuses (not newer, no position), leaves the country as it was and says which.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import log_failure
from src.osm.lane_work import is_waiting

_LOG = logging.getLogger(__name__)

#: ``state`` values of a job record. ``done`` covers every ended run whatever its ``outcome`` (the outcome word says how it ended).
STATES = ("queued", "running", "done")


#: How a daily-update job ended, as the task manager's detail line and the Places page's status line. Each is a locale key (x12), a fixed sentence: the specific ``reason`` the
#: run gave is in ``/api/osm/updates`` and the diagnostics member, never printed here, because some of them quote the network's own words.
OUTCOME_SENTENCES = {
    "applied": "Updated to the newest daily change file.",
    "current": "Already up to date: the mirror has nothing newer.",
    "stopped": "Stopped before the end of the files owed; the next update continues from here.",
    "refused": "Refused: airplane mode or protected mode stopped the fetch. Nothing was changed.",
    "unavailable": "The mirror could not be reached. Nothing was changed.",
    "mirror-unreadable": "The mirror's answer could not be read. Nothing was changed.",
    "rebaseline_needed": "The mirror no longer holds the files this country needs. Download its extract again, then update: the country will be cut again from it.",
    # Row 783: the job's own outcomes when the files no longer reach back and it re-baselines from an extract already downloaded.
    "rebaselined": "The mirror no longer held the files this country needed, so it was cut again from the extract downloaded since. The days between were not observed as changes.",
    "rebaseline_extract_unusable": "The mirror no longer holds the files this country needs, and the extract on this computer cannot start it again: it is not newer than the map data, or it carries no update position. Download its extract again, then update.",
    "rebaseline_failed": "Cutting this country again from the downloaded extract did not finish, so its map data cannot be used until it is cut again.",
    "rebaseline_not_started": "This country could not be cut again from the downloaded extract. Nothing was changed.",
    "rebaseline_unrecorded": "This country was cut again from the downloaded extract, but the days between could not be recorded as not observed; the map may call that stretch a re-cut by hand.",
    "superseded": "Something else cut or updated this country meanwhile, so the file was not applied.",
    "failed": "A change file did not apply and was rolled back. The country stands at the last good file.",
    "being-read": "This country is being read from its file. Update it when that has ended.",
    "read-unfinished": "The reading of this country did not finish. Continue the reading, then update.",
    "not-ready": "This country cannot be updated as it is: it needs a finished cut with a recorded position.",
}


#: Row 783: the line shown while the country is cut again from its downloaded extract (the Places page and the task manager), a locale key.
REBASELINING_SENTENCE = "Cutting the country again from the downloaded extract…"


class UpdateRefused(Exception):  # noqa: N818 - a refusal, named by what refused it, like ``RebaselineRefused``
    """The request was refused before any job existed; ``str(exc)`` is the sentence to show, ``kind`` says which gate."""

    kind = "refused"

    def __init__(self, kind: str, text: str) -> None:
        super().__init__(text)
        self.kind = kind


class ConsentRefused(UpdateRefused):
    """No ``consent: true``: the page's one online consent did not run for this request."""

    def __init__(self, text: str) -> None:
        super().__init__("consent", text)


class KillSwitchRefused(UpdateRefused):
    """The network kill switch is engaged (airplane mode): a named refusal, never a job that starts and fails."""

    def __init__(self, text: str) -> None:
        super().__init__("kill-switch", text)


_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_QUEUE: list[str] = []
_WORKER: threading.Thread | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _default_source_for(region: str):
    from src.osm.replication import GuardedDiffSource

    return GuardedDiffSource(region)


def _downloaded_extract(region: str) -> Path | None:
    """The map download of ``region`` when it FINISHED and its file is there; None otherwise (never downloaded, queued, running, paused,
    failed, or the file was removed). A download still in progress writes into the same file, so only a ``done`` entry is read."""
    from src.geo.osm_downloads import get_manager

    for entry in get_manager().list():
        if entry.get("key") == region and entry.get("status") == "done":
            path = Path(entry.get("dest") or "")
            return path if path.is_file() else None
    return None


def request_update(
    country: str,
    *,
    consent: bool,
    source_for: Callable[[str], Any] | None = None,
    kill_switch: Callable[[], bool] | None = None,
    run: Callable[..., Any] | None = None,
    extract_for: Callable[[str], Path | None] | None = None,
    reader: str | None = None,
) -> dict[str, Any]:
    """Queue an update of ``country`` (alpha-2 or alpha-3); returns the job record. Raises :class:`UpdateRefused` or ``ValueError``.

    ``source_for``, ``kill_switch``, ``run``, ``extract_for`` and ``reader`` are the seams the tests use (a fixture mirror, a switch, a
    synchronous runner, a fixture extract, the pure-Python reader); the defaults are the guarded mirror, the app's kill switch, a thread
    of the module's own, the finished map download of the cut's region, and the cut's default reader.
    """
    from src.ingest import kill_switch_active
    from src.osm.apply import KILL_SWITCH_TEXT
    from src.osm.ingest import country_codes

    alpha2, alpha3 = country_codes(country)
    if not consent:
        raise ConsentRefused("this fetch needs the online consent; it was not given")
    if (kill_switch or kill_switch_active)():
        raise KillSwitchRefused(KILL_SWITCH_TEXT)
    from src.osm.read_job import REFUSALS, is_reading

    if is_reading(alpha3):
        raise UpdateRefused("reading", REFUSALS["reading"])
    from src.safety.transport_watch import queue_mode

    qmode = queue_mode()  # R768/R772: the transport this click approved, read before the lock
    with _LOCK:
        job = _JOBS.get(alpha3)
        if job is not None and job["state"] in ("queued", "running"):
            if job["state"] == "queued" and not job.get("held_by"):
                # Row 867: the worker that was to take this job may never have started ("can't start new thread"); ask again.
                # Nothing happens while a worker is alive, and a held job still waits for "Resume the queue".
                _ensure_worker()
            return {**_public(job), "started": False}
        job = {
            "alpha3": alpha3,
            "alpha2": alpha2,
            "state": "queued",
            "queued_at": _now(),
            "started_at": None,
            "finished_at": None,
            "applied": 0,
            "owed": None,
            "outcome": None,
            "error_class": None,
            "from_sequence": None,
            "to_sequence": None,
            "owed_remaining": None,
            # R768/R772: why a queued update is HELD instead of started ("protected", "unprotected", "proxy", "settings",
            # "unverified"); only "Resume the queue" lifts it. The transport it was approved under stays private (``_``).
            "held_by": None,
            "phase": None,  # row 783: "rebaselining" while the country is being cut again from its downloaded extract
            "_queued_mode": qmode,
            "_args": {
                "source_for": source_for or _default_source_for, "kill_switch": kill_switch, "run": run,
                "extract_for": extract_for or _downloaded_extract, "reader": reader,
            },
        }
        _JOBS[alpha3] = job
        _QUEUE.append(alpha3)
        _ensure_worker()
        return {**_public(job), "started": True}


def _public(job: dict[str, Any]) -> dict[str, Any]:
    """The record as the route and the task manager may see it: counts, positions, an outcome word, a fixed sentence and, when the run
    itself raised, the exception CLASS. The run's own ``reason`` is NOT here: it can quote the network's or a library's words (a URL, a
    host), and nothing on a screen or in a response needs them (the log and the diagnostics member keep the facts)."""
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    if job.get("state") == "running" and _WORKER is not None and is_waiting(_WORKER.ident):
        out["phase"] = "waiting"  # for another job's work on the map data to end
    if job.get("state") == "done" and job.get("outcome") in OUTCOME_SENTENCES:
        out["sentence"] = OUTCOME_SENTENCES[job["outcome"]]
    return out


def _ensure_worker() -> None:
    """Start the worker if none is alive. Called with ``_LOCK`` held. A worker that died (an interrupt, an exit) is replaced by the next request."""
    global _WORKER
    if _WORKER is not None and _WORKER.is_alive():
        return
    worker = threading.Thread(target=_work, name="osm-update-worker", daemon=True)
    worker.start()  # row 867: registered only once started, so a start that raises leaves no thread ``wait_idle`` cannot join
    _WORKER = worker


def _work() -> None:
    global _WORKER
    from src.osm.apply import update_country
    from src.safety import transport_watch as tw

    me = threading.current_thread()
    try:
        while True:
            mode = tw.mode_now()  # one reading for this pick, outside the lock (it reads the settings)
            with _LOCK:
                alpha3 = None
                for a in _QUEUE:
                    queued = _JOBS[a]
                    if queued.get("held_by"):
                        continue
                    # R768/R772: a country queued under another transport than the one in force waits, named, for the click.
                    reason = tw.hold_reason(queued.get("_queued_mode"), mode)
                    if reason is not None:
                        queued["held_by"] = reason
                        continue
                    alpha3 = a
                    break
                if alpha3 is None:
                    _WORKER = None  # under the lock the enqueuer also holds, so a job queued now starts a new worker
                    return
                _QUEUE.remove(alpha3)
                job = _JOBS[alpha3]
                job["state"], job["started_at"] = "running", _now()
                args = dict(job["_args"])

            def progress(applied: int, owed: int, _job: dict[str, Any] = job) -> None:
                with _LOCK:
                    _job["applied"], _job["owed"] = applied, owed

            ended: dict[str, Any] = {"outcome": "failed", "error_class": "BaseException"}
            watch: tw.TransportWatch | None = None
            try:
                from src.osm.read_job import is_reading

                if is_reading(alpha3):  # a held update resumed meanwhile; this job already says "running", which a read waits for
                    ended = {"outcome": "being-read"}
                    continue
                runner = args["run"] or update_country
                kwargs: dict[str, Any] = {"source_for": args["source_for"], "on_progress": progress}
                if args["kill_switch"] is not None:
                    kwargs["kill_switch"] = args["kill_switch"]
                watch = tw.for_launch(mode)  # the run is bound to the transport its pick read (R768/R772)
                with tw.run(watch):
                    report = runner(alpha3, **kwargs)
                ended = {
                    "outcome": report.outcome,
                    "from_sequence": report.from_sequence,
                    "to_sequence": report.to_sequence,
                    "owed_remaining": report.owed_remaining,
                }
                if report.outcome == "rebaseline_needed":
                    # Row 783: local work on a file already on disk, outside the transport watch (no request is made).
                    ended.update(_rebaseline_from_download(alpha3, report.reason or "", args, job))
            except Exception as exc:  # noqa: BLE001 - recorded on the job as "failed" with the class only; logged in full here
                log_failure(_LOG, f"osm: the {alpha3} update job failed", exc, level=logging.WARNING)
                ended = {"outcome": "failed", "error_class": type(exc).__name__}
            except BaseException as exc:  # an interrupt or an exit: recorded below, then the worker ends with it
                ended = {"outcome": "failed", "error_class": type(exc).__name__}
                raise
            finally:
                # Whatever ended the run, an interrupt included, the job is not left "running": the page would poll it for ever.
                stopped_by = watch.stop_reason() if watch is not None and watch.latched else None
                with _LOCK:
                    if stopped_by is not None and ended.get("outcome") not in ("applied", "rebaselined"):
                        # R768/R772: a run stopped by a transport change goes back to the HEAD of the queue, held and named; its
                        # files already applied stay applied, and the operator's "Resume the queue" continues from there.
                        job.update(state="queued", started_at=None, held_by=tw.held_by_for(stopped_by), _queued_mode=mode)
                        _QUEUE.insert(0, alpha3)
                    else:
                        job.update(ended)
                        job["state"], job["finished_at"] = "done", _now()
    finally:
        with _LOCK:
            if _WORKER is me:
                _WORKER = None


def _rebaseline_from_download(alpha3: str, reason: str, args: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Row 783: cut the country again from its finished map download and publish the gap as a re-baseline. Returns the fields that
    replace the run's own on the job record; an empty dict leaves ``rebaseline_needed`` as the run ended it (no finished download)."""
    from src.osm.apply import RebaselineRefused, rebaseline
    from src.osm.block_read import half_done
    from src.osm.lane_models import OsmCountry
    from src.osm.replication import region_of
    from src.versioned import store

    def standing() -> tuple[str | None, int | None, str | None, bool]:
        with store.lane_session("osm") as s:
            row = s.query(OsmCountry).filter_by(alpha3=alpha3).one_or_none()
            if row is None:
                return None, None, None, False
            return row.status, row.extract_sequence, row.extract_name, half_done(row)

    try:
        _status, before_seq, name, _half = standing()
        region = region_of(name)
        path = args["extract_for"](region) if region is not None else None
    except Exception as exc:  # noqa: BLE001 - the lookup failed: nothing was cut, and the run's own ending (download again) stays true
        log_failure(_LOG, f"osm: the {alpha3} downloaded extract could not be looked up", exc, level=logging.WARNING)
        return {}
    if path is None:
        return {}
    with _LOCK:
        job["phase"] = "rebaselining"
    try:
        out = rebaseline(alpha3, path, reason=reason, reader=args.get("reader"))
    except RebaselineRefused as exc:  # nothing was cut: the extract on disk cannot be a new baseline, and the job says so
        log_failure(_LOG, f"osm: the {alpha3} re-baseline was refused", exc, level=logging.INFO)
        return {"outcome": "rebaseline_extract_unusable"}
    except Exception as exc:  # noqa: BLE001 - the cut's own report is on the country row; the job keeps the class only
        log_failure(_LOG, f"osm: the {alpha3} re-baseline did not finish", exc, level=logging.WARNING)
        # The sentence follows what the row says now, never the exception: a failure before the cut touched the row (an unreadable
        # file, a locked store) changed nothing; one inside the cut leaves the row failed, which every reader refuses; one after a
        # finished cut (the gap and cursor not written) leaves the new cut in place with the stretch unrecorded.
        try:
            status, after_seq, _name, half = standing()
        except Exception:  # noqa: BLE001 - the row cannot be read either: the cut's state is unknown, said as not finished
            status, after_seq, half = None, None, False
        if status == "complete" and half:
            outcome = "read-unfinished"  # some of the objects are the new file's already
        elif status == "complete" and after_seq == before_seq:
            outcome = "rebaseline_not_started"
        elif status == "complete":
            outcome = "rebaseline_unrecorded"
        else:
            outcome = "rebaseline_failed"
        return {"outcome": outcome, "error_class": type(exc).__name__, "owed_remaining": None}
    finally:
        with _LOCK:
            job["phase"] = None
    return {
        "outcome": "rebaselined",
        "from_sequence": out["from_sequence"],
        "to_sequence": out["to_sequence"],
        "owed_remaining": None,
    }


def resume_held(mode: str | None = None) -> int:
    """R768's queue ruling for the daily updates: the operator's "Resume the queue" re-stamps every queued country with the
    transport of that click (``mode``, the identity its token was checked against) and lifts its hold; the worker then starts them
    in order, each held again by the next pick if the transport changed meanwhile. Returns how many were held."""
    from src.safety.transport_watch import queue_mode

    qmode = queue_mode() if mode is None else mode
    held = 0
    with _LOCK:
        for a in _QUEUE:
            job = _JOBS[a]
            if job.get("held_by"):
                held += 1
            job["held_by"] = None
            job["_queued_mode"] = qmode
        if _QUEUE:
            _ensure_worker()
    return held


def jobs() -> list[dict[str, Any]]:
    """Every job record, queued and running first (in order), then the ended ones, newest first. Read-only copies."""
    with _LOCK:
        records = [_public(j) for j in _JOBS.values()]
        order = {a: i for i, a in enumerate(_QUEUE)}
    live = [r for r in records if r["state"] == "running"] + sorted(
        (r for r in records if r["state"] == "queued"), key=lambda r: order.get(r["alpha3"], 0)
    )
    ended = sorted((r for r in records if r["state"] == "done"), key=lambda r: r["finished_at"] or "", reverse=True)
    return live + ended


def wait_idle(timeout: float = 10.0) -> bool:
    """Block until the worker has drained the queue (for tests and shutdown); True when it did."""
    worker = _WORKER
    if worker is None:
        return True
    worker.join(timeout)
    return not worker.is_alive()


def _reset_for_tests() -> None:
    with _LOCK:
        _JOBS.clear()
        _QUEUE.clear()
