"""When small library parts are joined (docket row 1105 B, ruled R1069 Q4): by itself, only while the computer is idle.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``src/database/segment_merge.py`` joins two parts; this decides when. A look every :data:`PERIOD_S` costs nothing for a
library in one file (no part is open: it returns at once). With two small neighbouring parts it starts the background job
``part-merge``, shown in the task manager with a Cancel:

* IT GIVES WAY. While a collection pass runs, or somebody reads a part (a search, a page), it waits in place, holding no lock.
  An import, a restore, an encrypt, a repair or anything else that takes the machine or waits for the corpus leases ends it at
  its next safe point (its work stops in a fraction of a second; overwriting and removing the unfinished file can take some
  seconds more), and the join is tried again later. A shutdown and an erase end it the same way. So does a wait that lasts
  (:data:`GIVE_UP_S`): while the join holds its lease, the index backlog and the offline upkeep hold back.
* IT ASKS FOR ROOM: not while the computer runs on its battery, nor with less free memory than :func:`memory_needed_mb`, nor without
  the free space ``segment_merge.space_needed`` names. When a join is due and one of these is in the way, the task manager
  shows one waiting line with the reason (:func:`waiting_line`).
* A CANCEL holds until the app starts again: nothing restarts what the person stopped.

Local work: no network. ``OO_PART_MERGE_AUTOSTART=0`` declines the timer for one process.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from src.jobs.background import (
    BackgroundJob,
    Framed,
    JobContext,
    StartHeldForRestore,
    register_job,
    start_unless_restore_held,
    stop_all_count,
)
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger("jobs.part_merge")

KIND = "part-merge"
LABEL = "Joining small library parts"

#: After a start, before the first look: the parts are opened, caches warmed and paused work resumed in the first minutes.
START_DELAY_S = 240.0
PERIOD_S = 900.0
#: Free memory (MB) left to the rest of the app while a join runs. Before one starts it asks for this and as much again as the
#: two parts' files are large: its indexes are sorted in memory (never in a temporary file, which would be plaintext), and it
#: was measured at about a third of the files' size.
MIN_FREE_MB = 500.0
#: How long nobody must have read a part before the join goes on, and before the short moment every part is closed.
QUIET_S = 3.0
QUIET_BEFORE_SWAP_S = 15.0
#: How often a running join looks at all this (it is asked far more often).
_LOOK_EVERY_S = 0.1
_LOOK_ROOM_EVERY_S = 5.0
_WAIT_S = 0.25
#: How long a join waits in place for a collection pass or a reader before it ends, while it copies and before its last step
#: (longer there: the new file is done, and ending throws it away).
GIVE_UP_S = 60.0
GIVE_UP_BEFORE_SWAP_S = 300.0

#: Pairs that will be refused again for the same reason: not tried twice in one run of the app.
_LASTING = frozenset({"corpus_identity", "screening", "same_article", "orphan_rows", "schema", "identity",
                      "verify_identity", "verify_rows", "verify_index", "verify_check"})
#: These concern the whole library, not one pair: the run ends, and a later look tries again.
_WHOLE = frozenset({"unfinished", "delete_pending", "encrypt_pending", "space", "busy", "registry"})
_skip: set[tuple[int, int]] = set()
#: Pairs whose join ended in an error, and how often: after the second one the pair is skipped as above.
_failed: dict[tuple[int, int], int] = {}
_FAILURES = 2
#: How often a pair whose files changed while they were joined is tried in one run of the app: each try copies both.
_CHANGES = 5
_changed: dict[tuple[int, int], int] = {}
_settles = [0]
_SETTLES = 3
_counts: dict[tuple[int, Any, int | None], int | None] = {}
_waiting: list[Framed | None] = [None]


# --- what is in the way ------------------------------------------------------------------------------------------------


def _taken() -> bool:
    """Another operation owns the machine, or waits for the corpus leases this job holds. Unknown counts as taken."""
    try:
        from src.database.corpus_lease import someone_waits
        from src.scheduler.runner import owns_the_machine

        return bool(owns_the_machine() or someone_waits())
    except Exception:  # noqa: BLE001 - unknown ownership: not this job's turn
        return True


def _collecting() -> bool:
    try:
        from src.scheduler.runner import get_scheduler

        sched = get_scheduler()
        with sched._state_lock:
            return bool(sched._active)
    except Exception:  # noqa: BLE001 - an unreadable scheduler is never "idle"
        return True


def _on_battery() -> bool:
    try:
        import psutil

        read = getattr(psutil, "sensors_battery", None)  # absent where the platform has no reading
        state = read() if read is not None else None
        return state is not None and state.power_plugged is False
    except Exception:  # noqa: BLE001 - a computer that cannot say is treated as plugged in (a desktop has no battery)
        return False


def memory_needed_mb(a: Any, b: Any) -> float:
    from src.database.segment_merge import files_bytes

    return MIN_FREE_MB + files_bytes(a, b) / (1024 * 1024)


def _power_or_memory(need_mb: float) -> Framed | None:
    from src.database.maintenance import _available_mb_now

    if _on_battery():
        line = "Waiting until the computer is plugged in."
        return Framed(line, line)
    free = _available_mb_now()
    if free is not None and free < need_mb:
        need, have = round(need_mb * 1.048576 / 1000, 1), round(free * 1.048576 / 1000, 1)
        return Framed(f"Waiting for free memory: {need} GB needed, {have} GB free.",
                      "Waiting for free memory: {need} GB needed, {free} GB free.", need=need, free=have)
    return None


def _in_the_way(a: Any, b: Any) -> Framed | None:
    return _power_or_memory(memory_needed_mb(a, b)) or _room(a, b)


def _room(a: Any, b: Any) -> Framed | None:
    import shutil

    from src.database.segment_merge import space_needed
    from src.database.segment_open import corpus_folder

    need, free = space_needed(a, b), shutil.disk_usage(corpus_folder()).free
    if free >= need:
        return None
    n, f = round(need / 1e9, 1), round(free / 1e9, 1)
    return Framed(f"Waiting for free disk space: {n} GB needed, {f} GB free.",
                  "Waiting for free disk space: {need} GB needed, {free} GB free.", need=n, free=f)


def waiting_line() -> Framed | None:
    """Why a join that is due has not started, or None (nothing due, or it runs)."""
    return None if _JOB.status().get("running") else _waiting[0]


# --- the pair ----------------------------------------------------------------------------------------------------------


class _Reading(Exception):  # noqa: N818 - named for what happened, like MergeStopped
    """A reader holds a part, so the parts are not counted now."""


def _due(later: frozenset[tuple[int, int]] = frozenset()) -> tuple[Any, Any, int] | None:
    """The next pair and how many articles it holds, from the parts open now (each counted once while its file is the same).
    None without parts, or while something holds every join back. ``later``: pairs this run does not try again."""
    from src.database import segment_open
    from src.database.segment_merge import _blocked, pick_pair

    cur = segment_open.current_set()
    if cur is None or len(cur.segments) < 2 or not cur._done.is_set():
        return None
    counts: dict[int, int] = {}
    for s in cur.segments:
        ident = (s.seg_no, cur.opened_from(s.seg_no), s.generation)
        if ident[1] is None:
            continue
        if ident not in _counts:
            if segment_open.reading():
                raise _Reading  # somebody holds a part: its connection is not waited for here
            with cur.borrow(s.seg_no, background=True) as con:
                if con is None:
                    continue
                try:
                    _counts[ident] = int(con.execute("SELECT count(*) FROM articles").fetchone()[0])
                except Exception as exc:  # noqa: BLE001 - a damaged part, or a close that interrupted the count
                    log_failure(_LOG, "library parts: a part could not be counted; it is not joined", exc, level=logging.WARNING)
                    if cur.still_lent(con):
                        _counts[ident] = None  # its own trouble: not asked again while the file is the same
        known = _counts.get(ident)
        if known is not None:
            counts[s.seg_no] = known
    shared = _shared()
    try:
        from src.database.segments import registry

        if _blocked(shared) is not None:
            return None
        rows = registry(shared)
    finally:
        shared.close()
    pair = pick_pair(rows, counts, skip=frozenset(_skip) | later)
    return None if pair is None else (*pair, counts[pair[0].seg_no] + counts[pair[1].seg_no])


def _shared() -> Any:
    from src.api.unlock import main_db_path
    from src.database.connect import connect

    main = main_db_path()
    if main is None:
        raise RuntimeError("the library is not a file of this app")
    con = connect(main, check_same_thread=False)
    con.isolation_level = None
    con.execute("PRAGMA synchronous = FULL")  # the record of a join is on the disk before the first file is renamed
    con.execute("PRAGMA busy_timeout = 5000")  # it waits with the write gate held: another server's writer is not waited for long
    return con


# --- the job -----------------------------------------------------------------------------------------------------------


class _Pace:
    """What a join asks as it goes: go on, wait, or stop (:class:`segment_merge.MergeStopped`)."""

    def __init__(self, ctx: JobContext) -> None:
        self._ctx = ctx
        self._looked = self._looked_at_room = 0.0
        self.done = 0

    def stopping(self) -> bool:
        return bool(self._ctx.stopping or _taken())

    def _ask(self) -> None:
        from src.database.segment_merge import MergeStopped

        if self.stopping():
            raise MergeStopped("the join of two library parts was stopped; nothing was changed")
        now = time.monotonic()
        if now - self._looked_at_room >= _LOOK_ROOM_EVERY_S:
            self._looked_at_room = now
            why = _power_or_memory(MIN_FREE_MB)
            if why is not None:
                _waiting[0] = why
                raise MergeStopped("the join of two library parts waits; nothing was changed")

    def _wait_for(self, quiet_s: float, give_up_s: float, *, files: bool = False) -> None:
        """``files``: also for a start or a sweep that works on the part files, which the last step would refuse."""
        from src.database.segment_merge import MergeStopped
        from src.database.segment_open import files_in_use, seconds_since_read

        self._ask()
        until = time.monotonic() + give_up_s
        while _collecting() or seconds_since_read() < quiet_s or (files and files_in_use()):
            if time.monotonic() >= until:
                raise MergeStopped("the join of two library parts gave way; nothing was changed")
            time.sleep(_WAIT_S)
            self._ask()

    def step(self, articles: int) -> None:
        if articles:
            self.done += articles
            self._ctx.set_progress(done=self.done)
        now = time.monotonic()
        if now - self._looked < _LOOK_EVERY_S:
            return
        self._wait_for(QUIET_S, GIVE_UP_S)
        self._looked = time.monotonic()

    def quiet(self) -> None:
        self._wait_for(QUIET_BEFORE_SWAP_S, GIVE_UP_BEFORE_SWAP_S, files=True)

    def between(self) -> None:
        """Before the next pair is picked: a search that runs between two joins does not end the run."""
        self._wait_for(QUIET_S, GIVE_UP_S, files=True)


def _work(ctx: JobContext) -> dict[str, Any]:
    """Join pairs until none is due or something else needs the machine. Counts only."""
    from src.database.segment_merge import (
        MergeRefused,
        MergeStopped,
        MergeUnfinished,
        merge_pair,
    )
    from src.database.write import is_locked_error

    joined = articles = 0
    ended = "none_due"
    later: set[tuple[int, int]] = set()
    while not ctx.stopping:
        if _taken():
            ended = "gave_way"
            break
        pace = _Pace(ctx)
        try:
            pace.between()
            pair = _due(frozenset(later))
        except (MergeStopped, _Reading):
            _waiting[0] = None  # nothing is known to be due: the next look says whether something is, and what it waits for
            ended = "gave_way"
            break
        except Exception as exc:  # noqa: BLE001 - the shared file is busy, or the parts were closed meanwhile: another look
            log_failure(_LOG, "library parts: the parts to join could not be read", exc, level=logging.WARNING)
            ended = "busy"
            break
        if pair is None:
            _waiting[0] = None
            break
        a, b, articles_due = pair
        both = (a.seg_no, b.seg_no)
        try:
            _waiting[0] = _in_the_way(a, b)
        except OSError:
            ended = "busy"  # one of the files was replaced since
            break
        if _waiting[0] is not None:
            ended = "waiting"
            break
        ctx.set_progress(done=0, total=articles_due,
                         detail=Framed(f"Joining part {b.seg_no} into part {a.seg_no}", "Joining part {b} into part {a}",
                                       a=a.seg_no, b=b.seg_no))
        con = _shared()
        try:
            got = merge_pair(con, a, b, step=pace.step, stopping=pace.stopping, quiet=pace.quiet)
        except MergeStopped:
            ended = "gave_way"
            break
        except MergeRefused as exc:
            code = exc.code
            _LOG.info("library parts %d and %d were not joined (%s)", a.seg_no, b.seg_no, code)
            if code in _WHOLE:
                ended = code
                break
            if code == "changed":
                _changed[both] = _changed.get(both, 0) + 1
            lasting = code in _LASTING or _changed.get(both, 0) >= _CHANGES
            (_skip if lasting else later).add(both)  # a delete landed, an old copy is still there: another look
            _wait_until_open(str(a.file_name), pace.stopping, copies=False)
            continue
        except MergeUnfinished as exc:
            log_failure(_LOG, "library parts: a join was left for the next start", exc, level=logging.WARNING)
            ended = "unfinished"
            break
        except Exception as exc:  # noqa: BLE001 - this pair's own trouble (a damaged page): the other pairs are still joined
            log_failure(_LOG, "library parts: two parts could not be joined", exc, level=logging.WARNING)
            later.add(both)
            if getattr(exc, "reason", None) != "files_busy" and not is_locked_error(exc):  # else somebody else's work, not the pair's
                _failed[both] = _failed.get(both, 0) + 1
                if _failed[both] >= _FAILURES:
                    _skip.add(both)
            _wait_until_open(str(a.file_name), pace.stopping, copies=False)
            continue
        finally:
            con.close()
        joined += 1
        articles += got.articles
        _LOG.info("library part %d was joined into part %d (%d articles)", got.absorbed, got.seg_no, got.articles)
        if not _wait_until_open(str(a.file_name), pace.stopping):
            ended = "copies_left"  # they are still being overwritten, or could not be: the next look sees
            break
    return {"joined": joined, "articles": articles, "ended": ended}


def _wait_until_open(part: str, stopping: Callable[[], bool], *, copies: bool = True, wait_s: float = 60.0) -> bool:
    """The parts are opened again in the background after a join, and then the two old copies are removed; the next pair is
    picked from the open parts, and none is joined while an old copy is left. ``copies=False`` after a refusal: only the parts
    are waited for. False when it did not come to that, or something asked this job to stop."""
    from src.database import segment_open

    until = time.monotonic() + wait_s
    while True:
        cur = segment_open.current_set()
        if (cur is None or cur._done.is_set()) and not (copies and segment_open.earlier_copies_of(part)):
            return True
        if stopping() or time.monotonic() >= until:
            return False
        time.sleep(_WAIT_S)


# A writer (its last step changes the shared file's list of parts), cooperative, started only by the app: an import pauses it
# and its end looks again (row 1110).
_JOB = register_job(
    BackgroundJob(KIND, LABEL, _work, is_writer=True, cancellable=True, resume_after_import=lambda: look())
)


def _settle_again() -> None:
    """A join that a crash interrupted and the start could not settle (the write gate was busy, a backup held the files) keeps
    a part unread: the parts are opened again, which settles it first. At most :data:`_SETTLES` times in one run of the app:
    what cannot be proved stays as it is."""
    from src.database import segment_open
    from src.database.segment_merge import read_intent

    if _settles[0] >= _SETTLES:
        return
    con = _shared()
    try:
        there = read_intent(con) is not None
    finally:
        con.close()
    if there and not segment_open.starting():
        _settles[0] += 1
        segment_open.start_in_background()


def look() -> bool:
    """Start the job when a join is due and nothing is in the way. True when it was started. Never raises."""
    try:
        from src.database import segment_open

        asked = stop_all_count()  # row 1285: a shutdown that begins during this look is not followed by a start
        status = _JOB.status()
        if status.get("running"):
            return False
        _waiting[0] = None
        if not segment_open.writes_enabled() or segment_open.current_set() is None or status.get("state") == "cancelled":
            return False
        if _taken() or _collecting() or segment_open.seconds_since_read() < QUIET_S:
            return False
        _settle_again()
        pair = _due()
        _waiting[0] = None if pair is None else _in_the_way(pair[0], pair[1])
        if pair is None or _waiting[0] is not None:
            return False
        return start_unless_restore_held(_JOB, stop_seq=asked) == "started"
    except (StartHeldForRestore, _Reading, RuntimeError):
        return False  # held for an import, or it started a moment ago
    except Exception as exc:  # noqa: BLE001 - joining parts is never needed: every search reads them all as they are
        log_failure(_LOG, "library parts: the look for parts to join failed", exc, level=logging.WARNING)
        return False


# --- the timer ---------------------------------------------------------------------------------------------------------

_THREAD: threading.Thread | None = None
_STOP = threading.Event()
_LOCK = threading.Lock()


def _part_merge_loop(stop: threading.Event) -> None:
    if stop.wait(START_DELAY_S):
        return
    while not stop.is_set():
        look()
        stop.wait(PERIOD_S)


def start() -> bool:
    """Start the timer once per process; False when declined or already up."""
    global _STOP, _THREAD
    if os.environ.get("OO_PART_MERGE_AUTOSTART", "1").strip() == "0":
        return False
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive() and not _STOP.is_set():
            return False
        _STOP = threading.Event()  # each timer has its own, so one still ending is not woken again
        _THREAD = threading.Thread(target=_part_merge_loop, args=(_STOP,), name="oo-part-merge", daemon=True)
        _THREAD.start()
        return True


def stop() -> None:
    """The timer ends; a running job is asked to stop with every other one (``background.stop_all_jobs``)."""
    _STOP.set()
