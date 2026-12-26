"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism

Copyright (C) 2026 Ideotion

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>.

For inquiries, contact: open-omniscience@ideotion.com
"""

# FastAPI Backend for Open Omniscience
# This module provides the FastAPI backend for the Open Omniscience project,
# including endpoints for searching articles, exporting data, and listing sources.
# It also serves the HTML5 frontend static files and includes rate limiting.
# Author: Ideotion

import functools
import itertools
import logging
import mimetypes
import os
import re
import sys
import threading
import time
from array import array
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path

# isort: off
# R809: before any import below opens the data folder (see the module's docstring).
import src.api._panic_precheck  # noqa: F401
# isort: on
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from prometheus_client import Counter, Gauge, Histogram, make_asgi_app
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

# Import database models and session
from sqlalchemy.orm import Session
from sqlalchemy.sql.operators import ColumnOperators
from starlette.requests import HTTPConnection

# Router wiring (every include_router call) lives in _wiring.py (audit PR H).
from src.api._wiring import wire
from src.api.country_wire import CountryWireResponse
from src.api.country_wire import CountryWireResponse as JSONResponse
from src.api.search_filters import (
    AdvancedSearch,
    advanced_search_params,
    published_until,
    result_ordering,
)
from src.api.search_refusal import (
    refuse_exclusions_only,
    refuse_query_limits,
    refuse_unsearchable,
    search_query_http_error,
)
from src.catalog.provenance import (
    PROVENANCE_CLASSES,
    provenance_of,
)
from src.config.kv_store import KvWriteRefused
from src.database.file_identity import REPLACED_WORDS, StoreReplacedError
from src.database.fts import MAX_CANDIDATES as _MAX_FTS_CANDIDATES
from src.database.fts import SearchQueryError, has_ranked_part, search_ids
from src.database.models import Article, Source
from src.database.session import dispose_engine, get_db, init_db, session_scope
from src.ingest.feed_entry_date import FEED_DATE_HOVER, FEED_DATE_LABEL, feed_date_fields
from src.monitoring.secret_scrub import (
    http_detail,
    is_driver_text,
    log_failure,
    scrubbed,
    unicode_note,
)
from src.paths import ERASED_WORDS, DataFolderErased
from src.safety.state_file import BUSY_DETAIL as STATE_BUSY_WORDS
from src.safety.state_file import StateFileUnavailable
from src.utils.access_log import install_access_line_filter
from src.utils.log_query_scrub import query_shape
from src.utils.log_typed_text import text_said
from src.utils.logging_config import setup_logging, uvicorn_log_config

# Configure logging using shared config
from src.utils.publish_day import shown_moment
from src.utils.url_utils import fetched_host_fields, off_the_source_site
from src.versioned.store import SWAPPING_WORDS, LaneSwapping

# Import security utilities

logger = setup_logging("api")
# The server's access line names the request by its route template and a standard method, with no query: on the logger that makes
# the record, so it holds however the server is started (``src/utils/access_log.py``).
install_access_line_filter()

# Single source of truth for the app version: the installed package metadata
# (pyproject.toml). Falls back gracefully if running from an uninstalled tree.
try:
    APP_VERSION = _pkg_version("open-omniscience")
except PackageNotFoundError:  # pragma: no cover - only when not pip-installed
    APP_VERSION = "0.0.0+local"


def _seed_law_catalogue(session, seed_legal_sources, register_documents) -> None:
    """Seed the law portals and register the trackable documents; a law catalogue file that is there and cannot be used
    ends THIS step, named in the log and on the startup status (the status payload; the unlock page does not draw it),
    and not the steps after it. The curated ``configs/legal_sources.yml`` is also read by ``seed_default_sources``
    before this runs, and a failure THERE still ends the whole block as it always did (unreadable is not absent: it is
    not read as an empty catalogue either, and the next boot tries again)."""
    from src.api.startup_status import note
    from src.law.catalog import LawCatalogUnreadable

    try:
        seed_legal_sources(session)
        register_documents(session)
    except LawCatalogUnreadable as exc:
        log_failure(logger, "the law catalogue could not be read; its sources and documents were not seeded this boot", exc, level=logging.WARNING)
        note(f"Law sources and documents were not seeded this start: {http_detail(exc)}.")


def _note_boot_init_db() -> None:
    """Keep the per-step time of this process's cold ``init_db`` in the sentinel (STORE-02).

    It asks for the first completed record and not the last: before row 1076 the default start opened the store
    twice (once before the server came up, then warm in the lifespan), and the cold call is the one worth keeping;
    now it opens once, in the background open's thread. When no call has completed (the lifespan's own just raised) the latest record is kept instead: a
    call that failed is the one whose record names the step and the class. The unlock path carries its own
    record inside ``last_unlock``; a start with no unlock has nowhere else to keep one.
    Never raises: a record that cannot be kept must not fail a boot.
    """
    try:
        from src.database.init_steps import first_record, last_record
        from src.monitoring import page_reading, storage_events
        from src.monitoring.forensics import pages_at_boot, record_init_db

        record = first_record() or last_record()
        if record is not None:
            record_init_db(record)
            if record.get("complete"):
                # A start with no passphrase opened the store here; an unlock keeps its own line (``api/unlock.py``). A call that
                # raised (a locked store, at the launcher's first ``init_db``) opened nothing and keeps none. The pages reading is
                # the one ``record_session_start`` took from the file's own bytes before any connection existed: a store that is
                # encrypted has no header to read there, and says so (``encrypted-or-foreign``) rather than guessing.
                pages = pages_at_boot()
                storage_events.note_open("boot", total_ms=record.get("total_ms"), init_db=record, pages=pages)
                said = page_reading.line_of(pages)
                if said:
                    logger.warning("boot: %s", said)
    except Exception as exc:  # noqa: BLE001 - forensics never blocks a boot
        log_failure(logger, "could not keep the init_db step record", exc, level=logging.DEBUG)


def run_deferred_startup() -> None:
    """Everything that needs an OPEN database: schema/FTS, error log, janitor,
    seeds, metrics, scheduler. Runs at every unlocked lifespan (each step is
    idempotent — init_db has always self-healed a damaged schema on boot) and
    again the moment the operator unlocks/creates an encrypted store.

    Split into a fast, query-enabling ``init_db`` and the slower ``_run_startup_upkeep``
    so the web-unlock path can return the moment the DB is queryable and run the
    upkeep in the background (see src/api/unlock._finish_unlock). Called WHOLE and
    synchronously from the lifespan (plaintext / already-unlocked boot), where
    blocking is fine — there is no button to freeze."""
    from src.api.startup_status import set_startup

    set_startup("running", "opening the database")
    try:
        init_db()
    finally:
        # Also when init_db raised: with no earlier call completed, the failed call's record is the one kept and it names the step and
        # the class; when an earlier call DID complete (``serve``'s, before the server came up), that one is kept instead
        # (``first_record`` wins, as the function's docstring says).
        _note_boot_init_db()
    _run_startup_upkeep()
    set_startup("ready", "")


#: Row 1076 (audit D5-6): a real launch (``_serve()``) opens an unlocked store in a background thread, so the server answers
#: HTTP at once instead of after ``init_db`` and the startup upkeep (measured on a store's first boot before this: 12 s at
#: 10k articles, 55 s at 100k with no answer at all, while a first boot builds the indexes the file lacks). Off for an app
#: imported by tests or mounted elsewhere, where the lifespan runs the startup whole, as before.
_BOOT_IN_BACKGROUND = False
#: ``None`` (no background open in this process), ``"opening"`` (``init_db`` running: the opening gate answers instead of
#: the app) or ``"failed"`` (``init_db`` raised: the gate stays closed and says so). ``"open"`` once the store is queryable.
_boot_open_state: str | None = None
#: What the opening gate answers an API request while the store is being opened (a fixed sentence, never a path).
OPENING_WORDS = "the database is being opened: the app answers as soon as it is ready"
OPENING_FAILED_WORDS = "the database could not be opened: restart the app; the diagnostics log names the step"


#: Set by the shutdown: the background open stops at its next step (it cannot cut ``init_db`` itself), and the shutdown waits for it.
_boot_open_stop = threading.Event()
_boot_open_thread: threading.Thread | None = None

#: Row 1285: held while the shutdown sets ``_boot_open_stop`` and while the upkeep says "started", so that line never follows the
#: shutdown's. Nothing else goes under it: the shutdown takes it on the event loop's thread.
_upkeep_say_lock = threading.Lock()


class _UpkeepStopped(BaseException):  # noqa: N818 - a signal, not an error
    """Row 1285: the shutdown began, so the startup upkeep ends at its next step instead of running (and logging) the rest while the
    interpreter finalises. A ``BaseException``, so a step's own ``except Exception`` lets it through."""


def _upkeep_gate() -> None:
    """Row 1285: between two upkeep steps, end the upkeep once the shutdown began."""
    if _boot_open_stop.is_set():
        raise _UpkeepStopped


def _stops_at_shutdown(upkeep: Callable[[], None]) -> Callable[[], None]:
    """Row 1285: the upkeep ended by :func:`_upkeep_gate` says so in one line and returns, on whichever thread it runs."""

    @functools.wraps(upkeep)
    def run() -> None:
        try:
            upkeep()
        except _UpkeepStopped:
            _airplane_steps_of_a_stopped_upkeep()
            if not sys.is_finalizing():
                logger.info("the startup upkeep stopped at the shutdown; its remaining steps run at the next start")

    return run


def _airplane_steps_of_a_stopped_upkeep() -> None:
    """Row 1285: the upkeep's two airplane steps, for an upkeep the shutdown stopped before it reached them, so a stop never skips an
    airplane step: the socket guard is installed (idempotent) and, unless ``OO_NO_SCHEDULER=1`` (the processes that manage the kill
    switch themselves), the kill switch is engaged, under the upkeep's own rule: never over an operator's crossing online since this
    boot, never again when already engaged. Local only, no network. Never raises."""
    try:
        from src.ingest.airplane import install_airplane_socket_guard

        install_airplane_socket_guard()
    except Exception as exc:  # noqa: BLE001 - a shutdown-time step never raises
        log_failure(logger, "could not install the airplane socket guard at a stopped upkeep", exc, level=logging.ERROR)
    if os.getenv("OO_NO_SCHEDULER", "0") == "1":
        return
    try:
        from src.ingest import activate_kill_switch, crossed_online_since_boot, kill_switch_active

        if not kill_switch_active() and not crossed_online_since_boot():
            activate_kill_switch()
    except Exception as exc:  # noqa: BLE001 - a shutdown-time step never raises
        log_failure(logger, "could not engage airplane mode at a stopped upkeep", exc, level=logging.WARNING)



def _stop_background_open(timeout: float) -> threading.Thread | None:
    """For the shutdown (Opus read of #2695): ask the background open to stop at its next step and wait for it up to ``timeout``.
    Returns its thread when it is still running (the shutdown then closes the database to it), else None. Never raises."""
    try:
        with _upkeep_say_lock:  # row 1285: an upkeep's "started" line is either said before this or not at all
            _boot_open_stop.set()
        try:
            from src.api import boot_sequence

            boot_sequence.stop()  # row 1285: the boot sequence runs no further step
        except Exception:  # noqa: BLE001 - a shutdown step never raises  # nosec B110
            pass
        t = _boot_open_thread
        if t is None or not t.is_alive():
            return None
        t.join(max(0.0, timeout))
        return t if t.is_alive() else None
    except Exception:  # noqa: BLE001 - a shutdown step never raises
        return None


#: Row 1285: the startup upkeep's daemon threads: the unlock's upkeep (``api/unlock._finish_unlock``), the background open that runs
#: it after a plain or headless start (``oo-boot-open``, also waited for first, by ``_stop_background_open``) and the boot sequence
#: the upkeep starts (``api/boot_sequence``).
_UPKEEP_THREADS = ("oo-startup-upkeep", "oo-boot-open", "oo-boot-sequence")


def _join_upkeep_threads(timeout: float) -> list[str]:
    """For the shutdown (row 1285), after the stop is set: wait for the upkeep's threads to end at their next step, against ONE
    deadline. A daemon thread still writing its log while the interpreter finalised could abort the process at exit (CPython's
    "could not acquire lock for <stderr> at interpreter shutdown"). Returns the names still running. Never raises."""
    left: list[str] = []
    try:
        deadline = time.monotonic() + max(0.0, timeout)
        me = threading.current_thread()
        for t in threading.enumerate():
            if t is me or t.name not in _UPKEEP_THREADS:
                continue
            t.join(max(0.0, deadline - time.monotonic()))
            if t.is_alive():
                left.append(t.name)
    except Exception:  # noqa: BLE001 - a shutdown step never raises  # nosec B110
        pass
    return left


def _opening_gate_closed() -> bool:
    return _boot_open_state in ("opening", "failed")


def _start_deferred_startup_in_background() -> None:
    """Row 1076: ``run_deferred_startup`` off the lifespan, in the order the unlock path uses (``api/unlock._finish_unlock``):
    ``init_db``, airplane engaged, the store marked queryable (the gate opens), then the best-effort upkeep. The status is
    published before the thread starts, so the first request already meets the gate."""
    global _boot_open_state, _boot_open_thread
    from src.api.startup_status import mark_queryable, set_startup

    _boot_open_stop.clear()
    _boot_open_state = "opening"
    set_startup("running", "opening the database", queryable=False)

    def _body() -> None:
        global _boot_open_state
        try:
            try:
                init_db()
            finally:
                _note_boot_init_db()
        except Exception as exc:  # noqa: BLE001 - said on the status and by the gate, never a crashed thread
            if _boot_open_stop.is_set():
                # The app is stopping and closed the database to this thread: a stop, not a failed open (security read B).
                logger.info("the background open of the database was stopped by the shutdown")
                return
            log_failure(logger, "could not open the database at start", exc, level=logging.ERROR)
            _boot_open_state = "failed"
            set_startup("error", "opening the database", error=http_detail(exc), queryable=False)
            return
        if _boot_open_stop.is_set():
            return  # the app is stopping: no airplane step, no upkeep (it would start timers and threads after the shutdown)
        # Airplane engaged BEFORE the gate opens, exactly as at unlock: no request reaches the app before it is offline.
        # The upkeep engages it again unless the operator crossed online in between (src/api/main._run_startup_upkeep).
        if os.getenv("OO_NO_SCHEDULER", "0") != "1":
            try:
                from src.ingest import activate_kill_switch

                activate_kill_switch()
            except Exception as exc:  # noqa: BLE001 - never block the open on this; the upkeep tries again
                log_failure(logger, "could not engage airplane mode at start", exc, level=logging.WARNING)
        _boot_open_state = "open"
        mark_queryable()
        if _boot_open_stop.is_set():
            return
        try:
            _run_startup_upkeep()
            set_startup("ready", "")
        except Exception as exc:  # noqa: BLE001 - the store is queryable; report, never trap the user
            log_failure(logger, "startup upkeep failed", exc, level=logging.WARNING)
            set_startup("ready", "", error=http_detail(exc))

    try:
        _boot_open_thread = threading.Thread(target=_body, name="oo-boot-open", daemon=True)
        _boot_open_thread.start()
    except Exception as exc:  # noqa: BLE001 - e.g. "can't start new thread": open the store here instead, as before row 1076
        log_failure(logger, "could not start the background open; opening in the lifespan", exc, level=logging.WARNING)
        _boot_open_state = None
        run_deferred_startup()

def _say_leftover_copies() -> None:
    """Rows 1046/1048 (R1035, R1036): at start, the leftover copies in the data folder are said in the log, by count and size
    only (never a name or a path): the safety copies, and the copies an encryption that did not finish left beside a store. Both
    are listed, with their Delete buttons, under Import, Safety copies. Reads only; never removes anything; never blocks boot."""
    try:
        from src.backup import own_net
        from src.database import enc_leftover

        nets = own_net.list_copies()
        left = enc_leftover.list_leftovers()
        offered = sum(1 for c in nets.get("copies") or [] if c.get("deletable"))
        if nets.get("count"):
            logger.warning(
                "%s safety cop(ies) of the corpus in the data folder (%s bytes); %s can be deleted now under Import, Safety copies",
                nets.get("count"), nets.get("bytes"), offered,
            )
        if left:
            logger.warning(
                "%s copy(ies) left by an encryption that did not finish (%s bytes); listed under Import, Safety copies",
                len(left), sum(int(c.get("bytes") or 0) for c in left),
            )
    except Exception as exc:  # noqa: BLE001 - a statement must never block startup
        log_failure(logger, "leftover copies check failed", exc, level=logging.WARNING)


def _say_boot_library_change() -> None:
    """Row 553 (ruling point 3): when the pending imports' carried articles name an engine whose text-analysis libraries have changed
    since, the drain about to start extracts them again. Said in the log, and kept for the drain's first statement on screen (x12,
    ``/api/backup/reindex-backlog/resume/status``). Reads only; never starts anything, and never blocks boot."""
    try:
        from src.analytics.engine_change import libraries_text, record_boot_library_change
        from src.backup.merge import pending_library_change

        found = pending_library_change()
        if not (found.get("available") and found.get("changed")):
            # Unread or unchanged: nothing is claimed (the backlog's own lines still say what is owed).
            record_boot_library_change(None)
            return
        record_boot_library_change(found)
        n = found.get("articles")
        logger.warning(
            "the text-analysis libraries on this computer changed (%s): %s imported article(s) carried under the earlier versions "
            "are extracted again by the re-index that starts now",
            libraries_text(found.get("libraries") or []), "an unread number of" if n is None else n,
        )
    except Exception as exc:  # noqa: BLE001 - a statement must never block startup
        log_failure(logger, "library-change check of the re-index backlog failed", exc, level=logging.WARNING)


def _resume_reindex_backlog_at_boot(articles_pending: int) -> None:
    """AUTO-RESUME the deferred re-index at boot (Q205 = a, 2026-09-15).

    Until this existed, boot only LOGGED the backlog: a warning in a file, on a
    machine whose operator had closed the app mid-import exactly because they were
    told they could. The durable cursor and the drain job were both already there --
    ``reindex-resume`` is idempotent, stops at a batch boundary, and yields to an
    import's exclusive window -- so the only missing piece was the CALLER. That is
    the recorded dead-end shape (a state with no reader in the decision path), and
    Q203's "a durable cursor resumes stages 3-4 on the next boot" is the promise the
    dialog now makes on the app's behalf.

    OFF THE STARTUP PATH. The drain is the heaviest writer this process runs; blocking
    boot on it would make a large backlog an app that will not start (the recorded
    forensic-reader lesson: the worse the incident, the more likely the boot path is
    what pays for it). This function therefore only RECORDS the request with
    ``boot_sequence``, whose own thread runs the drain as the last of the three heavy
    start-up steps (the cache warm-up, the rollup's first build, then this), so that
    each begins only after the one before it has ended.

    ``OO_REINDEX_AUTORESUME=0`` declines it for one process. The caller has already
    gated on ``OO_NO_SCHEDULER`` for the surrounding block? No -- it has not, and
    that is deliberate: the backlog report runs on every boot including the test
    suite's, so THIS function does its own gating, and a test that drives the report
    must not silently acquire a live re-index (the recorded "adding an ACTION to a
    production path makes it a side effect of every test that drives it" lesson).
    """
    if os.getenv("OO_NO_SCHEDULER", "0") == "1":
        return
    if os.getenv("OO_REINDEX_AUTORESUME", "1").strip() == "0":
        logger.info(
            "re-index auto-resume declined by OO_REINDEX_AUTORESUME=0; %s article(s) "
            "stay pending and visible", articles_pending,
        )
        return
    # Not started here: the drain is the LAST of the three heavy start-up jobs (the cache warm-up
    # and the rollup's first build go first), so it is only asked for, and the boot sequence
    # starts it. See src/api/boot_sequence.py.
    from src.api import boot_sequence

    boot_sequence.request_reindex(articles_pending)


def _resume_counter_sweep_at_boot() -> None:
    """Row 422 P6: with no article left to re-index, ask for the drain anyway when the R22 counter-deferral marker is open.

    An import that left its counter sweep to the drain opened (and committed) the marker before skipping it; a process
    stopped before the drain's closing sweep leaves it open, so the counters read ``estimated``. The drain, started for
    the sweep alone through :func:`_resume_reindex_backlog_at_boot` (so under the same opt-outs), reconciles them and
    closes the marker. Nothing open: nothing asked for."""
    from src.api.boot_sequence import counters_owed_a_sweep

    if counters_owed_a_sweep():
        logger.info("keyword counters are owed a sweep left by an interrupted import; asking for the drain")
        _resume_reindex_backlog_at_boot(0)


def _arm_database_check() -> bool:
    """After an unexpected stop, hold collection from THIS call until the data files have been read once
    (database/verify.py). The upkeep's FIRST statement, before its first slow step (the planner statistics can take
    minutes on a large store): armed after it, an operator who goes online in that time would start a pass that
    writes to a file nothing has read. The boot-sequence thread, started at the upkeep's end, runs the check (its
    first step); it does nothing after a clean end."""
    if os.getenv("OO_NO_SCHEDULER", "0") == "1":
        return False
    from src.database import verify

    return verify.arm_at_boot()


def _stop_database_check() -> None:
    """Shutdown: the check after an unexpected stop (database/verify.py) reads on its own connections, so ask it to
    end at its next look, and a quit mid-check does not leave a table read running past the shutdown. Its file's entry
    stays ``running``, which is how the next start knows to read it again. Best-effort: never raises."""
    try:
        from src.database import verify

        verify.stop()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        logger.debug("could not stop the start-up database check (%s)", type(exc).__name__)
    try:
        from src.database import article_indexes

        article_indexes.stop()  # a quit is not a build that brought the process down: the attempt is given back
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        logger.debug("could not give back the article-list index attempt (%s)", type(exc).__name__)
    try:
        from src.database.fts_top import BUILDER

        BUILDER.stop()  # row 1093: the per-word top-list builder ends at its next look
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        logger.debug("could not stop the search top-list builder (%s)", type(exc).__name__)
    try:
        from src.database import repair

        repair.stop()  # the copy in hand ends at its next batch; the attempt is given back like the index build's
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        logger.debug("could not stop the repair of the damaged library file (%s)", type(exc).__name__)


def _ends_the_check_wait(fn):
    """The wait for the start-up check ends however ``fn`` ends unless the boot-sequence thread, which runs the check,
    was started: an exception on the way to that thread must not leave collection waiting for a check no one runs."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        finally:
            from src.database import verify

            verify.withdraw_unless_handed_over()

    return wrapper


def _refresh_segment_run_token(when: str) -> None:
    """R862 (1): a new run token for the shared file and the at-rest record, at each start and each clean close, so a pending
    source delete is finished without a click only in the file of this run. Writes nothing on a corpus without segment files.
    Best-effort: a missed refresh only lengthens the run a put-back copy is accepted within."""
    try:
        from src.database.connect import locked_state
        from src.database.drive_pin import on_frozen_drive
        from src.database.segment_delete import refresh_run_token
        from src.database.session import DB_FILE

        # Only on a store this process has open: a locked, fresh or gone-drive store is never connected to here (the shutdown
        # write-back's own guards, src/database/shutdown_checkpoint.py).
        db = Path(DB_FILE) if DB_FILE and DB_FILE != ":memory:" else None
        if db is None or not db.exists() or on_frozen_drive(db) or locked_state(db) not in ("unlocked-plaintext", "unlocked-encrypted"):
            return
        from src.database import encrypt_at_start

        if encrypt_at_start.waiting():  # row 1021: a start asked to encrypt opens nothing before the page's answer
            return
        with session_scope() as s:
            refresh_run_token(s)
    except Exception as exc:  # noqa: BLE001 - never blocks a start or a close
        log_failure(logger, f"the corpus run token was not refreshed at {when}", exc, level=logging.DEBUG)


@_ends_the_check_wait
@_stops_at_shutdown
def _run_startup_upkeep() -> None:
    """The post-``init_db`` startup work (planner stats, error log, janitor, seeds,
    metrics, cache warm, airplane). Split out so the unlock path can run it in a
    background thread while the DB is already queryable. Every step is best-effort
    and idempotent; phases are published for the unlock progress view.

    Row 1285: once the shutdown began, the upkeep ends at its next step (``_upkeep_gate``) and says so once. On its daemon thread it
    used to run its remaining steps after the shutdown, each refused the database and logged with a traceback (and "started" after
    "shut down cleanly"), and a thread writing to stderr while the interpreter finalised could abort the process at exit."""
    from src.api.startup_status import mark_phase

    _arm_database_check()  # first, before any stop check: once the upkeep has started, a check owed after an unclean end is written down
    _upkeep_gate()
    # R742: stores left plaintext beside an encrypted library (an encryption whose later steps failed, before or after this fix)
    # are finished here, under the key just proven, in the background like the rest of the upkeep. A store that fails stays pending,
    # is logged by class, and the app stays usable; Settings and the doctor say which.
    _key = None
    _upkeep_gate()
    try:
        from src.database.connect import get_passphrase

        _key = get_passphrase()
        if _key:
            from src.database import at_rest_state

            mark_phase("finishing the encryption of the other stores")
            at_rest_state.finish_pending(_key)
    except Exception as exc:  # noqa: BLE001 - upkeep must never block startup
        log_failure(logger, "finishing the at-rest encryption of the other stores failed", exc, _key, level=logging.WARNING)
    _upkeep_gate()
    _refresh_segment_run_token("start")
    _upkeep_gate()
    mark_phase("refreshing search statistics")
    # Query-planner statistics (performance batch 2026-06-12): bounded ANALYZE
    # on first boot at a schema, PRAGMA optimize after — best-effort, never
    # blocks startup, and repeat boots are near-free.
    _upkeep_gate()
    try:
        from src.database.maintenance import optimize_at_boot
        from src.database.session import engine as _engine

        optimize_at_boot(_engine)
    except Exception as exc:  # noqa: BLE001 - upkeep must never block startup
        log_failure(logger, "planner-statistics refresh failed", exc, level=logging.WARNING)
    # R101 on a store written before 0.5.1: recompute the keyword counters without the quarantined articles, once.
    # init_db already bumped the epoch and marked the counters estimated (src/analytics/quarantine_transition.py),
    # so this runs here, after the store is queryable on the unlock path, rather than holding the store closed:
    # tens of seconds on a large store. Best-effort and idempotent; a failure keeps the counters marked estimated.
    _upkeep_gate()
    try:
        from src.analytics.quarantine_transition import heal_r101_transition
        from src.database.session import engine as _r101_engine

        heal_r101_transition(_r101_engine)
    except Exception as exc:  # noqa: BLE001 - upkeep must never block startup
        log_failure(logger, "R101 keyword counter recompute failed", exc, level=logging.WARNING)
    _upkeep_gate()
    _say_leftover_copies()
    # The re-index BACKLOG, stated at boot (the mandatory guard on the 2026-07-29
    # option-(a) ruling). Since the merge no longer copies the incoming corpus's
    # derived rows, an un-re-indexed import has NO keywords -- honoured structurally
    # everywhere, but it trades a bounded staleness for an UNBOUNDED invisibility if
    # the backlog is ever lost. So it is said out loud once per boot, and a read
    # FAILURE is said too rather than passing for "nothing pending".
    _upkeep_gate()
    try:
        from src.backup.merge import reindex_backlog

        _bk = reindex_backlog()
        if not _bk.get("available"):
            logger.warning("could not read the re-index backlog: %s", _bk.get("reason"))
        elif _bk.get("batches_pending"):
            logger.warning(
                "%s imported article(s) across %s import(s) are merged but not yet "
                "re-indexed -- they carry no keywords until it finishes",
                _bk.get("articles_pending"), _bk.get("batches_pending"),
            )
            # Row 553 (ruling point 3): BEFORE the drain is asked for, so its first statement can say why it re-extracts.
            _say_boot_library_change()
            _resume_reindex_backlog_at_boot(int(_bk.get("articles_pending") or 0))
        else:
            _resume_counter_sweep_at_boot()
    except Exception as exc:  # noqa: BLE001 - a report must never block startup
        log_failure(logger, "re-index backlog check failed", exc, level=logging.WARNING)
    # R830 (row 408 PR 3): imported articles still queued for the junk screening (the app stopped before the background worker
    # reached them) are screened now, off the startup path; the worker yields to an import. OO_SCREENING_AUTOSTART=0 declines it.
    _upkeep_gate()
    from src.analytics.screening_drain import kick_if_pending

    kick_if_pending()
    # Row 1085 (R1055): a confirmation of sample-checked articles the person started and did not stop resumes, off the startup path.
    _upkeep_gate()
    from src.analytics.sample_confirm import resume_if_requested

    resume_if_requested()
    # Row 1093 (R1057): the search top lists are built in the background, idle only, from two minutes after this on.
    _upkeep_gate()
    try:
        from src.database.fts_top import BUILDER as _top_lists

        _top_lists.start()
    except Exception as exc:  # noqa: BLE001 - the lists are never needed: every search can rank every match
        log_failure(logger, "search top lists not started", exc, level=logging.WARNING)

    # R827 R7(a) / R830 stop rule (3): an import activation checked only on the tables it wrote, whose whole-file
    # check never ran (the process stopped first), is checked once here, read-only, in the background. A failure
    # names the run's safety copy as the state to return to, in the import dialog's last-run status.
    _upkeep_gate()
    try:
        from src.backup.merge import unverified_activation

        if unverified_activation() is not None:
            import threading as _owed_threading

            from src.backup.import_queue import get_import_queue

            _owed_threading.Thread(
                target=get_import_queue().check_owed_at_start, name="oo-import-owed-check", daemon=True
            ).start()
    except Exception as exc:  # noqa: BLE001 - a check that cannot start stays owed: the record is kept
        log_failure(logger, "could not start the owed whole-file check of the corpus", exc, level=logging.WARNING)

    # Rolling WARNING+ error log (the debug bundle's heart) — best-effort.
    _upkeep_gate()
    try:
        from src.monitoring.errorlog import install as _install_errorlog
        from src.monitoring.errorlog import tidy_records as _tidy_error_log

        _install_errorlog()
        _tidy_error_log()
    except Exception as exc:  # noqa: BLE001 - logging must never block startup
        log_failure(logger, "could not install the error-log handler", exc, level=logging.WARNING)
    # Slow-query listener (recursive-augmentation log #3) — records statements slower
    # than OO_SLOW_QUERY_MS into a bounded ring buffer; SQL shape only, best-effort.
    _upkeep_gate()
    try:
        from src.database.session import engine as _sq_engine
        from src.monitoring.slowquery import install as _install_slowquery

        _install_slowquery(_sq_engine)
    except Exception as exc:  # noqa: BLE001 - instrumentation must never block startup
        log_failure(logger, "could not install the slow-query listener", exc, level=logging.WARNING)
    # Reclaim staging dirs orphaned by a crashed restore (DB-reliability batch).
    _upkeep_gate()
    try:
        from src.backup.artifact import cleanup_stale_staging

        _n = cleanup_stale_staging()
        if _n:
            logger.info(f"removed {_n} stale restore staging dir(s)")
    except Exception as exc:  # noqa: BLE001 - the janitor must never block startup
        log_failure(logger, "stale-staging cleanup failed", exc, level=logging.WARNING)
    # R799 (row 338): a plaintext snapshot's private folder a crash left in the data folder (and beside the library when that sits
    # inside it) is removed, only under the conditions the sweep lists; anything else with its name start is logged, masked, and
    # left. One changed in the last minutes is left for the off-peak sweep (src/scheduler/maintenance.py), which runs it again.
    _upkeep_gate()
    try:
        from src.api.unlock import main_db_path as _snap_db_path
        from src.database.connect import sweep_snapshot_leftovers
        from src.paths import data_dir as _snap_data_dir

        _live = _snap_db_path()
        for _folder in {Path(_snap_data_dir()), *([_live.parent] if _live is not None else [])}:
            sweep_snapshot_leftovers(_folder)
    except Exception as exc:  # noqa: BLE001 - the janitor must never block startup
        log_failure(logger, "snapshot leftover sweep failed", exc, level=logging.WARNING)
    # W5 (2026-07-26 hardware diagnostics): the recurring off-peak sweep
    # (src.scheduler.maintenance.run_idle_maintenance) is the primary backstop
    # for aged pre-restore-*.db safety-net snapshots, but an instance that
    # restarts occasionally may not accumulate much scheduler idle time before
    # the next restart -- sweep once at boot too, beside the janitor above.
    _upkeep_gate()
    try:
        from src.backup.merge import prune_pre_restore_snapshots_by_age

        _removed = prune_pre_restore_snapshots_by_age(overwrite=False)  # row 1497: a start never waits for an overwrite
        if _removed:
            logger.info(f"pruned {len(_removed)} aged pre-restore snapshot(s)")
    except Exception as exc:  # noqa: BLE001 - the janitor must never block startup
        log_failure(logger, "pre-restore snapshot age sweep failed", exc, level=logging.WARNING)
    # Bundled initial super-groups (maintainer-ruled 2026-06-11): created only
    # where missing; the user's own curation always wins. Offline, best-effort.
    _upkeep_gate()
    try:
        from src.analytics.supergroup_seed import seed_supergroups

        with session_scope() as _s:
            seed_supergroups(_s)
    except Exception as exc:  # noqa: BLE001 - seeding must never block startup
        log_failure(logger, "super-group seeding failed", exc, level=logging.WARNING)
    # Curated source catalog. CRITICAL (maintainer 2026-06-18 field log: an
    # ENCRYPTED store — the default — unlocked via the web came up with only ~1
    # source and almost nothing to collect). The only seed call used to live in
    # main(), which runs BEFORE the web unlock while the store is still locked, so
    # the catalog never seeded for encrypted installs. run_deferred_startup runs at
    # EVERY unlock, and the seed is idempotent (dedup by domain), so it fills the
    # ~3,200-source catalog once and is near-free on later boots. Data collection is
    # the heart of the project — it must have sources. Gated by OO_AUTOSEED.
    _upkeep_gate()
    if os.getenv("OO_AUTOSEED", "1") != "0":
        from src.api.startup_status import mark_phase as _mp

        _mp("loading the source catalog")
        try:
            from src.ingest.seed_sources import seed_default_sources
            from src.law.catalog import register_documents, seed_legal_sources

            with session_scope() as session:
                seeded = seed_default_sources(session)
                _seed_law_catalogue(session, seed_legal_sources, register_documents)
                # Channel-implied tags (2026-07-17): law/wikipedia/statistics/… sources
                # carry their class tag so tag-based filters find their articles.
                # Idempotent append-only heal over a bounded candidate set.
                from src.catalog.provenance import ensure_channel_tags

                ensure_channel_tags(session)
                # SHIPPED QUALIFICATION VERDICTS (2026-09-04 ruling): adopt what earlier
                # instances already measured onto sources this one has never judged, so a
                # fresh install starts with app-qualified sources rather than re-earning
                # every verdict from scratch. Idempotent and near-free after the first
                # boot -- it only touches rows still reading 'unqualified'. A local
                # verdict always wins, in both directions.
                from src.catalog.qualification_overlay import apply_overlay, log_outlet_holds

                adopted = apply_overlay(session)
                # THE CURATED CATALOGUE IS QUALIFIED BY RULING (2026-09-10): after the
                # overlay -- so a shipped, MEASURED verdict for a catalogue domain lands
                # first and wins -- every hand-vetted catalogue row still unqualified and
                # never judged is stamped qualified and starts the six-month re-check
                # clock. Idempotent: one indexed query and no writes on later boots.
                from src.catalog.qualification import stamp_curated_catalog

                curated = stamp_curated_catalog(session)
            if seeded.get("created"):
                logger.info("Seeded %d catalog sources at startup.", seeded["created"])
            if curated.get("stamped"):
                logger.info(
                    "Stamped %d curated catalogue source(s) qualified by ruling "
                    "(%d already qualified, %d disqualified kept).",
                    curated["stamped"], curated.get("already_qualified", 0),
                    curated.get("disqualified", 0),
                )
            if adopted.get("adopted"):
                logger.info(
                    "Adopted %d shipped qualification verdict(s) (%d qualified, "
                    "%d disqualified); %d local verdict(s) kept.",
                    adopted["adopted"], adopted.get("qualified", 0),
                    adopted.get("disqualified", 0), adopted.get("kept_local", 0),
                )
            log_outlet_holds(logger, curated, adopted)
        except Exception as exc:  # noqa: BLE001 - seeding must never block startup
            log_failure(logger, "could not seed the source catalog at startup", exc, level=logging.WARNING)
    # WITHDRAW, NEVER RE-ADMIT, what the history already refused (2026-09-30, diagnostics
    # rank 14): a source whose live status is not 'disqualified' although its newest judging
    # attempt says so goes back to disqualified. LOCAL DATABASE ONLY, so airplane mode does
    # not stop it, and only the direction that takes a source OUT of collection -- restoring
    # 'qualified' stays an operator's call. ONLY a source whose live verdict is the shipped
    # catalogue's own stamp (or nothing) is touched: a verdict measured here is never changed
    # by an imported history on its own (rule 12 = b). Every change is kept in a revert
    # record. Not gated by OO_AUTOSEED: it is a reconciliation of history, not a seed;
    # OO_QUALIFICATION_AUTO_REPAIR=0 (set only by the test conftest) switches it off.
    _upkeep_gate()
    try:
        from src.catalog.qualification_integrity import auto_repair_inversions

        repaired = auto_repair_inversions()
        if repaired.get("repaired"):
            logger.info(
                "Restored %d source(s) to disqualified: their newest judging attempt says "
                "disqualified (revert record kept).", repaired["repaired"],
            )
    except Exception as exc:  # noqa: BLE001 - a repair that could not run never blocks startup
        log_failure(logger, "could not reconcile qualification inversions at startup", exc, level=logging.WARNING)
    # The inversions that repair leaves (a verdict measured here that an imported history disagrees
    # with) are listed for an EARLY LOCAL RE-CHECK: the qualification pass takes them ahead of its
    # ordinary queue, within its own budget. Changes no verdict; local database only.
    _upkeep_gate()
    try:
        from src.catalog.qualification_integrity import flag_inversions_for_recheck

        flagged = flag_inversions_for_recheck()
        if flagged.get("flagged"):
            logger.info("%d source(s) flagged for an early local re-check.", flagged["flagged"])
    except Exception as exc:  # noqa: BLE001 - an ordering hint that could not be written never blocks startup
        log_failure(logger, "could not flag qualification inversions for re-check at startup", exc, level=logging.WARNING)
    _upkeep_gate()
    try:
        from src.api.startup_status import mark_phase as _mp

        _mp("counting your corpus")
        with session_scope() as session:
            ARTICLES_COUNT.set(session.query(Article).count())
            SOURCES_COUNT.set(session.query(Source).count())
    except Exception as exc:  # noqa: BLE001 - never block startup on metrics
        log_failure(logger, "Could not initialise metrics at startup", exc, level=logging.WARNING)

    # Boot-cold cache warm (field test 2026-06-22, §1.3): the in-memory insights read
    # cache is empty after a restart, so the FIRST Home/Insights open pays the cold
    # whole-corpus aggregation. warm_cache already runs after each scrape pass, but at
    # boot no pass has run (airplane mode), so a user who boots and stays offline still
    # hits the cold query on the first click. Pre-compute the default views ONCE in a
    # background thread — the SAME local DB read, just moved off the user's first click.
    # Non-blocking, best-effort, zero network. Gated by OO_NO_SCHEDULER so tests/headless
    # setups (which run synchronously and manage their own state) skip the bg thread.
    _upkeep_gate()
    if os.getenv("OO_NO_SCHEDULER", "0") != "1":
        import threading

        def _warm_insights_cache() -> None:
            try:
                from src.api.insights import warm_cache

                with session_scope() as session:  # own session: created inside the thread
                    warm_cache(session)
            except Exception as exc:  # noqa: BLE001 - a cache warm must never affect the app
                if not _boot_open_stop.is_set():
                    log_failure(logger, "boot-time insights cache warm failed", exc, level=logging.WARNING)
                elif not sys.is_finalizing():  # row 1285: ended by the shutdown: the class only, no traceback
                    logger.info("boot-time insights cache warm ended during the shutdown (%s)", type(exc).__name__)

        # The warm-up, the rollup's first build and the re-index resume run one after the other
        # in this one thread (diagnostics cause C: all three at once got the process killed).
        from src.api import boot_sequence

        if not _boot_open_stop.is_set():  # row 1076: never started after the shutdown asked the startup to stop
            threading.Thread(
                target=boot_sequence.run, args=(_warm_insights_cache,), name="oo-boot-sequence", daemon=True
            ).start()
            from src.database import verify

            # The check (the sequence's first step) is that thread's now. Only when it started: a sequence the shutdown kept
            # from starting hands nothing over, so ``withdraw_unless_handed_over`` still disarms the armed check.
            verify.hand_over()

    # Content-first (maintainer 2026-06-13): the app BOOTS IN AIRPLANE MODE
    # (offline) every time — nothing scrapes until the operator crosses online
    # once (the one consent, POST /api/scheduler/start), after which collection
    # is continuous. Zero-network boot is preserved AND now explicit/visible: we
    # engage the offline state at boot and never auto-start scraping (the old
    # autostart-at-boot is retired by this ruling).
    #
    # Socket-level backstop FIRST, then engage offline: while airplane mode is on, no
    # non-loopback packet can leave this process by ANY path (a missed call site, a
    # third-party lib, a DNS prefetch). The guard is transparent while online, so it
    # costs nothing during collection. It is installed whatever OO_NO_SCHEDULER says
    # (R646): a headless instance an operator later takes offline needs it as much as a
    # desktop one, and OO_AIRPLANE_SOCKET_GUARD=0 is the only switch that leaves it out.
    # Row 1285: no stop check before these two steps (an upkeep stopped earlier runs them in ``_stops_at_shutdown``): a stop never
    # skips an airplane step.
    try:
        from src.ingest.airplane import install_airplane_socket_guard

        install_airplane_socket_guard()
    except Exception as exc:  # noqa: BLE001 - never block startup; the serving gate then refuses every request (R644)
        log_failure(logger, "could not install the airplane socket guard at boot", exc, level=logging.ERROR)
    # Only the ENGAGE is gated by OO_NO_SCHEDULER, so tests/headless setups, which
    # manage the kill switch themselves, are untouched.
    if os.getenv("OO_NO_SCHEDULER", "0") != "1":
        try:
            from src.ingest import (
                activate_kill_switch,
                crossed_online_since_boot,
                kill_switch_active,
            )

            if kill_switch_active():
                # Row 1026 (R1050): already engaged (the unlock path engages it synchronously before this upkeep). Engaging it
                # again would close an AI-egress window the operator opened meanwhile and stop the install it covers, which only
                # an explicit stop may end.
                logger.info("Boot airplane engage: already engaged, left as it is.")
            elif crossed_online_since_boot():
                # On the UNLOCK path this function runs in a background thread, and a
                # new instance's upkeep (catalog seed, ANALYZE, counts, cache warm) is
                # slow enough that the first-launch wizard sits on screen throughout
                # it. unlock.py has ALREADY engaged airplane synchronously, so the only
                # thing this line can still do is revoke a decision the operator took
                # in between -- silently, because their POST had already returned
                # online:true. That was the intermittent "stays in airplane mode with
                # no explanation" (field report 2026-08-02).
                logger.info(
                    "Boot airplane engage SKIPPED: the operator crossed online during "
                    "startup upkeep, and a boot step must not revoke that decision."
                )
            else:
                activate_kill_switch()
                logger.info(
                    "Booted in airplane mode (offline); awaiting the online consent to collect."
                )
        except Exception as exc:  # noqa: BLE001 - never block startup
            log_failure(logger, "Could not engage airplane mode at boot", exc, level=logging.WARNING)
        # The off-peak maintenance window (orphan prune, counter reconcile, vacuum) is
        # otherwise run only by the collection loop, which an offline instance never
        # starts. Idempotent across unlocks; local only, zero network.
        try:
            from src.scheduler.offline_maintenance import start as _start_offline_maintenance

            if not _boot_open_stop.is_set():  # row 1076: not started after the shutdown stopped it
                _start_offline_maintenance()
        except Exception as exc:  # noqa: BLE001 - maintenance must never block startup
            log_failure(logger, "could not start the offline maintenance timer", exc, level=logging.WARNING)
        # The storage guard's supervisor (WAL pinned past this machine's limit, or the drive
        # nearly full: pause collection, name the holder, resume by itself). After unlock by
        # construction -- this function only runs once the store is open -- and idempotent
        # across unlocks. Reads file sizes and the drive's free bytes; zero network, and no
        # database connection unless an engaged WAL latch runs its drain.
        try:
            from src.scheduler.storage_guard import start as _start_storage_guard

            if not _boot_open_stop.is_set():  # row 1076: not started after the shutdown stopped it
                _start_storage_guard()
        except Exception as exc:  # noqa: BLE001 - a guard must never block startup
            log_failure(logger, "could not start the storage guard", exc, level=logging.WARNING)

    # The seeding above parsed each catalogue once and kept the parse for the second seed of a plaintext launch; it is not
    # kept for the life of the server (later reads parse as they always did).
    _upkeep_gate()
    from src.ingest.seed_sources import forget_parsed_catalogues

    forget_parsed_catalogues()
    with _upkeep_say_lock:  # row 1285: never after the shutdown's "shut down cleanly"
        _upkeep_gate()
        logger.info(f"Open Omniscience API {APP_VERSION} started")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan. When the store is encrypted and no passphrase is
    available yet (and on first launch without OO_DB_PLAINTEXT), the app boots
    LOCKED: only the unlock flow is served; the deferred startup runs the
    moment the operator supplies THE passphrase. A plaintext store boots
    exactly as before — never a lock screen over a plaintext file."""
    # Fail closed on any loop but the stdlib's (R642): a server started some other way than _serve (``python -m uvicorn
    # src.api.main:app`` defaults to uvloop) would run on a loop whose resolves and connects bypass the airplane socket guard, and the
    # loop cannot be changed from inside it -- so the app refuses to start, before anything else here runs.
    import asyncio as _asyncio

    if not _event_loop_is_stdlib(_asyncio.get_running_loop()):
        logger.error(SERVER_EVENT_LOOP_REFUSAL)
        raise RuntimeError(SERVER_EVENT_LOOP_REFUSAL)
    global _serving_loop_checked
    _serving_loop_checked = True
    # The airplane guard is armed HERE, before any request (R644): ``_ServingGate`` answers 503 until it is, and the unlock flow of a
    # locked store is served before ``run_deferred_startup`` (which arms it again, idempotently) ever runs. Transparent while online.
    # Whatever OO_NO_SCHEDULER says (R646): only OO_AIRPLANE_SOCKET_GUARD=0 leaves it out.
    try:
        from src.ingest.airplane import install_airplane_socket_guard

        install_airplane_socket_guard()
    except Exception as exc:  # noqa: BLE001 - the gate then refuses every request, which is the fail-closed answer
        log_failure(logger, "could not install the airplane socket guard at start", exc, level=logging.ERROR)
    from src import cpu_fit

    for _name, (_version, _missing) in cpu_fit.BLOCKED.items():  # here, where every start passes: locked, unlocked or opened in the background
        logger.warning("%s; ./install.sh, run online, installs a version that fits", cpu_fit.sentence(_name, _version, _missing))
    # A start forgets the job threads an earlier shutdown in this process refused (R689): they ended with it, and a test's next client
    # is a new app, not the one that stopped.
    try:
        from src.database.after_shutdown import arm_exit_disposal
        from src.database.after_shutdown import clear as _clear_after_shutdown

        _clear_after_shutdown()
        arm_exit_disposal()  # a stop that skips the lifespan's shutdown still closes the jobs out and disposes, at exit
    except Exception as exc:  # noqa: BLE001 - never blocks a start
        log_failure(logger, "could not reset the shutdown's job refusal", exc, level=logging.WARNING)
    # Row 1076: a stop an earlier lifespan of this process set (its shutdown) never reaches this start's upkeep.
    _boot_open_stop.clear()
    try:
        from src.api import boot_sequence as _boot_sequence

        _boot_sequence.allow()  # row 1285: likewise for the boot sequence's stop
    except Exception as exc:  # noqa: BLE001 - never blocks a start
        log_failure(logger, "could not reset the boot sequence's stop", exc, level=logging.WARNING)
    # Row 840: the same for the download retries' timers, which a process on its way out no longer starts.
    try:
        from src.ingest.download_retry import allow_retry_timers

        allow_retry_timers()
    except Exception as exc:  # noqa: BLE001 - never blocks a start
        log_failure(logger, "could not reset the download retries' shutdown latch", exc, level=logging.WARNING)
    # Row 567: the keyword-index retry's shutdown latch is the same kind of thing: an earlier shutdown set it, and this is a new app.
    try:
        from src.analytics.bulk_build import allow_heal_retry

        allow_heal_retry()
    except Exception as exc:  # noqa: BLE001 - never blocks a start
        log_failure(logger, "could not reset the keyword index retry's shutdown latch", exc, level=logging.WARNING)
    # The same for the repair's stop flag: an earlier shutdown in this process raised it, and from here on a stop is THIS start's. Done
    # here, before the boot thread exists, and never at the repair step: a quit during the start-up check must still stop the repair.
    try:
        from src.database import repair as _repair

        _repair.reset_for_start()
    except Exception as exc:  # noqa: BLE001 - never blocks a start
        log_failure(logger, "could not reset the repair's stop", exc, level=logging.WARNING)
    # The same guard ``_serve`` sets first, for a server that was not started by it (``python -m uvicorn src.api.main:app --loop asyncio``,
    # which the encrypted click-through uses): before the boot record below names the mechanism, and before any request can bring a
    # typed passphrase into this process. ``connect`` guards every place it hands a key to the engine as well.
    try:
        from src.monitoring.secret_scrub import guard_process

        guard_process()
    except Exception as exc:  # noqa: BLE001 - a guard that cannot be engaged never blocks startup; the boot record says so
        log_failure(logger, "could not engage the core-dump guard", exc, level=logging.DEBUG)
    # Row 1255: the same for the api log's clean-up (row 1237), for a server that was not started by ``_serve``, before any request.
    try:
        from src.utils.log_query_scrub import STATE as _log_scrub_state

        if _log_scrub_state.get("done") is None:
            from src.utils.logging_config import scrub_api_log_for_server

            scrub_api_log_for_server()
    except Exception as exc:  # noqa: BLE001 - the clean-up never blocks startup; the next start tries again
        log_failure(logger, "could not clean past search text out of the api log", exc)
    # The take of the passphrases out of the environment happens at the first import of ``connect``: it has to come before the boot
    # record reads its outcome and before any child (the kernel-log read below) inherits the environment. Importing this module opens
    # no store (a test pins it: an open here would delete the leftover ``-wal`` the boot record is about to read), so this line is the
    # guarantee. An import opens nothing.
    try:
        from src.database import connect  # noqa: F401 - the take
    except Exception as exc:  # noqa: BLE001 - a store that cannot be imported is reported where it is opened, never here
        log_failure(logger, "could not import the store at start", exc, level=logging.DEBUG)
    from src.api.unlock import app_lock_state, main_db_path

    # Row 1021: a request to encrypt at start left beside a library that is already encrypted is removed before the first look
    try:
        from src.database import encrypt_at_start

        encrypt_at_start.drop_beside_an_encrypted_library(main_db_path())
    except Exception as exc:  # noqa: BLE001 - bookkeeping must never block startup
        log_failure(logger, "could not look at a request to encrypt at start", exc, level=logging.DEBUG)

    # Clean-shutdown sentinel (session forensics, 2026-07-09): stamp 'running' now,
    # 'clean' at shutdown — the next boot then reports an unclean end honestly (the
    # 4-day field run died silently of OOM with no in-app trace; this is the flight
    # recorder that makes the next such death self-explaining).
    try:
        from src.monitoring.forensics import data_dir_persistence, record_session_start
        from src.monitoring.session_hwm import capture_previous

        # record_session_start() takes the -wal reading BEFORE anything can open the
        # store (S0.1) — keep it first, and keep nothing that touches the database
        # above it.
        _prev = record_session_start()
        # Snapshot the PREVIOUS session's own memory peaks before this one starts
        # overwriting them (S0.4).
        capture_previous()
        # Ask the HOST how the previous session ended (S0.3, ruled always/local-only).
        # On a BACKGROUND thread: a hung journalctl must never delay a boot.
        try:
            from src.monitoring.forensics import start_kernel_evidence_read

            start_kernel_evidence_read(_prev)
        except Exception as exc:  # noqa: BLE001 - forensics must never block startup
            log_failure(logger, "could not start the kernel-log read", exc, level=logging.DEBUG)
        # A11: honestly warn ONCE at boot if the corpus is on a provably-volatile root
        # (RAM-backed / Qubes disposable), pointing at the opt-in persistent OO_DATA_DIR.
        # Never "stop using disposable VMs" — only how to keep the corpus.
        _persist = data_dir_persistence()
        if _persist.get("at_risk") is True:
            from src.utils.log_typed_scrub import PERSISTENCE_SAID

            logger.warning("data-dir persistence: %s", PERSISTENCE_SAID.decode())  # row 1241: never the folder's path
        # R711: a data folder shared with other files (a home folder, a drive root...) is said at every start; both pages show
        # it too (data-volume.js), because an emergency wipe there removes only the app's own files.
        from src.paths import data_dir as _scope_dir
        from src.safety.data_scope import startup_warning

        _scope_note = startup_warning(_scope_dir())
        from src.paths import LAUNCH as _launch
        from src.utils.log_typed_scrub import LEFT_ASIDE_SAID, SCOPE_SAID

        # row 1241: these lines never carry a folder's path; the pages name the folders
        if _scope_note:
            logger.warning("data folder: %s", SCOPE_SAID.decode())
        if _launch.state == "two-libraries":
            logger.warning("data folder: %s", LEFT_ASIDE_SAID.decode())
    except Exception as exc:  # noqa: BLE001 - forensics must never block startup
        log_failure(logger, "could not stamp the session sentinel", exc, level=logging.WARNING)
    # Row 1493: this server's own record in the data folder, whatever its lock state: an emergency wipe from another copy of the app on this folder ends it.
    from src.safety import other_servers as _other_servers

    _other_servers.register()
    try:
        from src.safety import ephemeral as _ephemeral

        _ephemeral.watch_the_launcher()  # row 1392: a temporary session whose launcher was killed erases itself
    except Exception as exc:  # noqa: BLE001 - never blocks a start; the next temporary session erases what is left
        log_failure(logger, "could not watch the temporary session's launcher", exc, level=logging.WARNING)

    # Import/export run journals that never reached run_end: marked here, BEFORE the
    # lock check, because they need no database (only files under data_dir()) and
    # because "what happened to last night's import?" is asked on a LOCKED store, by
    # an operator who came back to a dead app. Same flight-recorder family as the
    # session sentinel above -- and it answers the question the sentinel cannot: not
    # "did the app die" but "what was it doing when it did".
    try:
        from src.backup.runlog import promote_incomplete_runs

        promote_incomplete_runs()
    except Exception as exc:  # noqa: BLE001 - a forensic marker must never block startup
        log_failure(logger, "could not mark incomplete run journals", exc, level=logging.DEBUG)
    # Row 824: then the import queue, so a run the app did not survive is settled now (its staged items and their skipped twins read
    # "interrupted", their run journals say so) rather than at the first status call. One JSON file read, no database; after the
    # promotion above, so a journal the kill left open is marked incomplete first.
    try:
        from src.backup.import_queue import get_import_queue

        get_import_queue()
    except Exception as exc:  # noqa: BLE001 - a forensic marker must never block startup
        log_failure(logger, "could not settle the import queue's last run", exc, level=logging.DEBUG)

    # Q1011: the machine reading (cores, RAM, free disk) is taken here, BEFORE the lock
    # check -- it needs no database and no network, so a store that boots locked still
    # has one for Settings -> Storage to show once it is unlocked.
    try:
        from src.config.hardware_reading import record_boot_reading

        record_boot_reading()
    except Exception as exc:  # noqa: BLE001 - a reading must never block startup
        log_failure(logger, "could not take the boot hardware reading", exc, level=logging.DEBUG)

    # The data-drive watchdog (R86): started before the lock check, since a drive can be
    # pulled while the unlock screen is up. A no-op unless the first-launch step marked
    # a chosen folder.
    try:
        from src.safety.data_volume import MONITOR, mark_booted

        mark_booted()
        MONITOR.start()
    except Exception as exc:  # noqa: BLE001 - a watchdog must never block startup
        log_failure(logger, "could not start the data-drive watchdog", exc, level=logging.WARNING)

    # R683: weather slices now live in the encrypted store; delete the plaintext folder older
    # versions wrote (its file names hashed unrounded places, its files named them). It needs no key,
    # so it runs BEFORE the lock check: an install that is never unlocked again keeps no location on
    # disk. A no-op once it is gone.
    try:
        from src.weather.openmeteo import purge_plaintext_cache

        _n_wx = purge_plaintext_cache()
        if _n_wx:
            logger.info(f"deleted {_n_wx} plaintext weather file(s) left by an older version")
    except Exception as exc:  # noqa: BLE001 - the janitor must never block startup
        log_failure(logger, "plaintext weather cache purge failed", exc, level=logging.WARNING)

    state = app_lock_state()
    if state.startswith("unlocked"):
        if _BOOT_IN_BACKGROUND:
            _start_deferred_startup_in_background()  # row 1076: the server answers while the store opens
        else:
            run_deferred_startup()
    else:
        logger.info(f"started LOCKED ({state}): serving the unlock flow only")
        # The files cannot be read without the key, so nothing is armed; a check that is due is written down as
        # owed, so closing the app from the lock screen does not cancel it.
        try:
            from src.database import verify as _verify_owed

            _verify_owed.owe_at_locked_boot()
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never take the lock screen down
            logger.debug("could not record the database check as owed (%s)", type(exc).__name__)
    # Event-loop-block watchdog (recursive-augmentation log #2) — runs on the live loop
    # for the whole app lifetime; records loop lag (heavy sync work on the loop) with the
    # in-flight requests. Best-effort; started regardless of lock state (freezes can
    # happen during the unlock flow too — that was the reported symptom).
    try:
        from src.monitoring.latency import start_watchdog

        start_watchdog()
    except Exception as exc:  # noqa: BLE001 - the watchdog must never block startup
        log_failure(logger, "could not start the event-loop watchdog", exc, level=logging.WARNING)
    yield

    # Row 1358: an emergency wipe still erasing is finished before anything else here, however long it takes. This step has no time limit and comes before the
    # server ends the process by the stop signal it was sent (the power button, a logout, a service stop), which cut the wipe after 30 s.
    try:
        from src.api import control_lane as _control_lane

        await _asyncio.to_thread(_control_lane.finish_wipes)
    except Exception as exc:  # noqa: BLE001 - the wait at the process's end is still there
        log_failure(logger, "could not wait for the emergency wipe at the shutdown", exc, level=logging.WARNING)

    # Row 1076 (Opus read and security reads of #2695): FIRST, a stop that comes while the store is still being opened in the
    # background stops that open at its next step and waits for it (bounded), so nothing it would start (timers, the boot sequence,
    # the storage guard) starts after the steps below stopped them. One still running after the wait is closed to the database with
    # the jobs.
    _boot_open_left = _stop_background_open(15.0)
    if _boot_open_left is not None:
        logger.warning("the background open of the database was still running at the shutdown disposal")

    # S0.2: stamp the teardown's own phases. The sentinel used to hold two states,
    # so a death DURING this window — stopping the scheduler thread, then disposing a
    # pool whose close checkpoints an encrypted store — read exactly like a death
    # hours earlier, mid-collection. Each step now says where it got to.
    try:
        from src.monitoring.forensics import record_shutdown_phase

        record_shutdown_phase("shutting-down", reason="lifespan shutdown")
    except Exception as exc:  # noqa: BLE001 - best-effort
        log_failure(logger, "could not stamp the shutdown phase", exc, level=logging.DEBUG)

    # Row 840: a download retry (row 821) waits on a daemon timer no step below joins. Noted here, before the scheduler's
    # stop (a join of up to 10 s), so one falling due from this step on queues nothing and starts no fetch. The in-app stops
    # noted it earlier, when they were requested (src/safety/shutdown.py); for a Ctrl-C or a SIGTERM from outside this is the
    # first note, so a retry due while uvicorn waited for the requests in flight (up to 30 s) is not covered.
    try:
        from src.ingest.download_retry import note_shutdown

        note_shutdown()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error stopping the download retries on shutdown", exc, level=logging.WARNING)

    # Row 1341: a feed being read is let go now, so the scheduler's stop below does not wait for it.
    try:
        from src.ingest.feed_reader import stop_all as _stop_feed_readers

        _stop_feed_readers()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error ending the feed readers on shutdown", exc, level=logging.WARNING)

    # Stop the scheduler thread cleanly if it is running (no-op otherwise). A pending
    # resume is retired FIRST, so its watcher cannot start collection again on a
    # process that is going down (SCHED-1).
    try:
        from src.scheduler.runner import cancel_pending_resume, get_scheduler

        cancel_pending_resume()
        get_scheduler().stop()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error stopping scheduler on shutdown", exc, level=logging.WARNING)
    try:  # again: a feed whose download was in flight above can have started a reader since
        _stop_feed_readers()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error ending the feed readers on shutdown", exc, level=logging.WARNING)
    _stop_database_check()
    try:
        from src.scheduler.offline_maintenance import stop as _stop_offline_maintenance

        _stop_offline_maintenance()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error stopping offline maintenance on shutdown", exc, level=logging.WARNING)
    try:
        # The storage guard's supervisor drains the WAL through the corpus engine: stop it
        # BEFORE the engine is disposed. stop() waits up to two seconds for a drain in flight; one
        # queued longer on the write gate may still be running, and a checkout after the disposal
        # only opens a fresh connection on a process that is going down.
        from src.scheduler.storage_guard import stop as _stop_storage_guard

        _stop_storage_guard()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error stopping the storage guard on shutdown", exc, level=logging.WARNING)

    # The registered background jobs (backfills, enrichments, the mailbox pull: src/jobs/background.py) write through the same engine and nothing
    # stopped them before the disposal (audit A-029): one still writing keeps its connection checked out, so the write-back below cannot
    # fold the log, and the exit then ends its unit. Ask them to stop and wait for all of them against ONE 5 s deadline: each commits per
    # unit, so a cancellable one ends at its next unit, and 5 s is half the scheduler stop's own 10 s join above, so a shutdown a service
    # manager times at about 90 s is not spent here. A job still running after it is named in the log, by its kind only (its arguments can
    # hold a passphrase). NOT covered: the backup import queue, the .eml import manager, the re-index managers and the backup threads, which
    # are not registry jobs and keep their own stops; nor the request-bound AI streams (the streamed POST /api/llm/bulk, ai.py's extract and
    # prompt runs), which stop at their next line once the server drops the connection and may still commit the article they are on. Not in the forensics record: its ``dispose`` member has no byte room left (R201, tests/test_session_forensics_budget.py).
    # The repair of a damaged library file IS a registry job, registered ``cancellable=False`` because its switch must never be cut
    # halfway and a late finish must not read as cancelled. It is stopped by its own flag, which ``_stop_database_check`` above raised
    # before this wait (its copy ends at the next batch); this wait then covers it like any other job, and a repair still running past
    # the deadline stops before its swap once the database is closed to jobs below (R689).
    try:
        # Row 567: the keyword-index retry ends first, so no pass reopens the store or starts the heal after this point.
        from src.analytics.bulk_build import stop_heal_retry

        stop_heal_retry(2.0)
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error stopping the keyword index retry on shutdown", exc, level=logging.WARNING)
    try:
        from src.jobs.background import stop_all_jobs

        jobs_left = stop_all_jobs(5.0)
        if jobs_left:
            logger.warning("background jobs still running at the shutdown disposal: %s", ", ".join(jobs_left))
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error stopping the background jobs on shutdown", exc, level=logging.WARNING)
    # Row 1067 (audit D5-7, the A-029 shape one level down): a re-index computes in worker PROCESSES, which no thread stop reaches. A
    # SIGTERM right after a re-index started left its forkserver and three workers (~290 MB each) running past the app. Every live pool's
    # workers are ended here, after the jobs had their deadline to stop cleanly, and the forkserver is stopped. Only the power button's
    # own stop did this before (src/safety/shutdown.py).
    try:
        from src.analytics import reindex_job as _reindex_job
        from src.analytics.reindex_parallel import stop_forkserver, terminate_live_pools

        # A running Settings re-index is paused first (kept resumable), so it stops at its next window instead of carrying on serially.
        if _reindex_job._MANAGER is not None:
            _reindex_job._MANAGER.pause()
        terminate_live_pools()
        stop_forkserver()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error ending the re-index worker processes on shutdown", exc, level=logging.WARNING)
    # Row 1285: the startup upkeep (an unlock's, or the background open's) and the boot sequence were told to stop with the background
    # open (their next step does not start) and their long steps by the stops above (the check, the index build, the top lists, the
    # repair, the jobs); they are waited for here, up to 10 s more, while the database is still open to them, so none is still logging
    # when the interpreter finalises. Here rather than first, so those stops have already reached their steps: the wait costs nothing
    # when no upkeep runs, and the full 10 s only when a step with no stop of its own (the cache warm-up, the rollup's first build,
    # the first catalogue seed, the background open's init_db) is still running. One still running is closed to the database below.
    _upkeep_left = _join_upkeep_threads(10.0)
    if _upkeep_left:
        logger.warning("startup upkeep still running at the shutdown disposal: %s", ", ".join(_upkeep_left))
    # A job past the deadline keeps its thread, and the disposal below would not stop it writing: the pool opens a fresh connection on
    # its next checkout. From here on the database is closed to jobs (those threads by name, any job thread, their helper threads and
    # the manual collection pass), whatever the wait found, even if the wait itself failed (R689).
    try:
        from src.database.after_shutdown import close_for_jobs
        from src.jobs.background import running_job_threads

        # Row 1067 (Opus read of #2695): the Settings re-index is not a registry job, and its pool's workers were just ended, so a window
        # still in flight falls back to computing in its own thread: that thread is closed to the database too.
        # The upkeep's own threads (the unlock's upkeep, the boot sequence) are closed to it as well (security reads of #2695).
        _reindex_threads = [(t, t.name) for t in threading.enumerate()
                            if t.name in ("reindex-job", "oo-boot-sequence", "oo-startup-upkeep") and t.is_alive()]
        close_for_jobs([*running_job_threads(), *_reindex_threads,
                        *([(_boot_open_left, "boot-open")] if _boot_open_left is not None else [])])
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown
        log_failure(logger, "Error closing the database to background jobs on shutdown", exc, level=logging.WARNING)

    # Write the log back into the database BEFORE the pool is disposed: the disposal closes only the connections that are IN the pool,
    # and SQLite writes the log back when the LAST connection on the file closes, so one still checked out (a pass the scheduler's
    # stop gave up on) leaves the whole log for the next open to pay for (measured: 100 % left, plain and encrypted). Never waits for
    # a reader, takes no time cap, and records what it did either way (``src/database/shutdown_checkpoint.py``).
    _refresh_segment_run_token("close")  # R862 (1): a clean close starts a new run, before the write-back folds the log
    shutdown_checkpoint: dict | None = None
    try:
        # its own phase: the step can take as long as the write-back (about 90 s for 1.4 GB, where a service manager's stop timeout is about
        # as long), and a death inside it must not read as a death "during shutdown" with the previous step as its last word. The 90 s is an
        # unreproduced field observation: a 1.57 GB appended log checkpointed in 3.2 s on a fast cloud disk on 2026-11-14 (item (a) of
        # docs/testing/PERF_FIGURES_REMEASURE_2026-11-14.md)
        from src.monitoring.forensics import record_shutdown_phase

        record_shutdown_phase("writing-back")
    except Exception as exc:  # noqa: BLE001 - best-effort
        log_failure(logger, "could not stamp the write-back phase", exc, level=logging.DEBUG)
    try:
        from src.database.shutdown_checkpoint import checkpoint_before_dispose

        shutdown_checkpoint = checkpoint_before_dispose()
    except Exception as exc:  # noqa: BLE001 - best-effort shutdown; the disposal below runs whatever this did
        log_failure(logger, "Error writing the log back before the shutdown disposal", exc, level=logging.WARNING)

    disposed = dispose_engine()
    try:
        from src.database.after_shutdown import note_lifespan_disposed

        note_lifespan_disposed()
    except Exception as exc:  # noqa: BLE001 - best-effort
        log_failure(logger, "could not note the lifespan's disposal", exc, level=logging.DEBUG)
    try:
        from src.monitoring.forensics import dispose_facts, record_shutdown_phase

        record_shutdown_phase("dispose-done", facts=dispose_facts(disposed, shutdown_checkpoint))
    except Exception as exc:  # noqa: BLE001 - best-effort
        log_failure(logger, "could not stamp the dispose phase", exc, level=logging.DEBUG)
    try:
        from src.monitoring.session_hwm import flush as _flush_hwm

        _flush_hwm()  # persist this session's peaks past the write throttle
    except Exception as exc:  # noqa: BLE001 - best-effort
        log_failure(logger, "could not flush the session high-water marks", exc, level=logging.DEBUG)
    try:
        from src.monitoring import storage_events as _storage_events

        _storage_events.flush()  # the storage journal's last write; a hard kill is covered by the entries still open in the file
    except Exception as exc:  # noqa: BLE001 - best-effort
        log_failure(logger, "could not flush the storage journal", exc, level=logging.DEBUG)
    try:
        from src.monitoring.forensics import record_clean_shutdown

        record_clean_shutdown()
    except Exception as exc:  # noqa: BLE001 - best-effort
        log_failure(logger, "could not stamp the clean-shutdown sentinel", exc, level=logging.WARNING)
    _other_servers.unregister()
    logger.info("Open Omniscience API shut down cleanly")


async def _note_dispatch(request: HTTPConnection) -> None:
    """Application-level dependency: stamp the moment routing handed this request to its endpoint (``latency.before_dispatch_ms``).
    ``HTTPConnection`` and not ``Request``, so a WebSocket route added later gets the same dependency without a TypeError.
    ``async`` on purpose: a sync dependency would take a thread of the pool the endpoint is about to wait for, and change what it
    measures."""
    try:
        from src.monitoring import latency as _lat

        _lat.note_dispatched(request.scope)
    except Exception:  # noqa: BLE001 - instrumentation must never affect the request
        pass


# The interactive API pages (Swagger at /docs, ReDoc at /redoc) are OFF unless OO_API_DOCS=1 (A-021, R411).
# Both pages are shells that make the BROWSER fetch their scripts, styles, favicon (and, for ReDoc, a web font)
# from third-party hosts (cdn.jsdelivr.net, fastapi.tiangolo.com, fonts.googleapis.com): a breach of "no external
# resource" in a tool whose pages are otherwise served from the install alone. The switch is the developer's
# informed choice; /openapi.json (the schema, plain JSON, no third-party fetch) stays on either way.
_API_DOCS_ON = os.getenv("OO_API_DOCS", "0") == "1"

# Initialize FastAPI app
# `default_response_class`: every JSON payload leaves in its WIRE country form (alpha-3, Q304);
# Python inside keeps speaking alpha-2. One boundary, src/api/country_wire.py.
app = FastAPI(
    title="Open Omniscience API",
    version=APP_VERSION,
    lifespan=lifespan,
    default_response_class=CountryWireResponse,
    dependencies=[Depends(_note_dispatch)],
    docs_url="/docs" if _API_DOCS_ON else None,
    redoc_url="/redoc" if _API_DOCS_ON else None,
)

# Prometheus metrics
REQUEST_COUNT = Counter(
    "open_omniscience_requests_total", "Total HTTP Requests", ["method", "endpoint", "http_status"]
)
REQUEST_LATENCY = Histogram(
    "open_omniscience_request_latency_seconds",
    "HTTP request latency in seconds",
    ["method", "endpoint"],
)
ACTIVE_REQUESTS = Gauge("open_omniscience_active_requests", "Number of active HTTP requests")
ARTICLES_COUNT = Gauge("open_omniscience_articles_count", "Total number of articles in database")
SOURCES_COUNT = Gauge("open_omniscience_sources_count", "Total number of sources configured")

# Add Prometheus metrics endpoint
metrics_app = make_asgi_app()
app.mount("/metrics", metrics_app)

# Rate limiter setup
from src.api import export_slots
from src.api.cross_site import refuse_cross_site_get
from src.api.export_slots import (
    ARTICLES,
    ExportCutLayer,
    ExportSlot,
    MadeInPieces,
    Reader,
    export_reader,
    export_slot,
)  # row 798, registered with the middlewares below
from src.api.ratelimit import limiter

app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)

# CORS middleware - more secure configuration
# In production, set ALLOWED_ORIGINS environment variable with comma-separated origins
allowed_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(
    ","
)

# Fixed: Remove trailing whitespace and empty strings from allowed origins
allowed_origins = [origin.strip() for origin in allowed_origins if origin.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    # The app has no cookies/sessions/auth, so credentials are never needed; allowing
    # them is a latent misconfiguration if origins are ever widened (S-007).
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    # The app has NO authentication, so `Authorization` was dead surface; `Origin` and
    # `User-Agent` are browser-controlled headers a page cannot set in a CORS request, so
    # listing them bought nothing. The frontend only ever sends JSON, so `Content-Type`
    # (plus the simple `Accept`) is all the preflight needs.
    allow_headers=["Content-Type", "Accept"],
    expose_headers=["Content-Length", "Content-Type"],
    max_age=600,  # 10 minutes: a no-auth loopback API gains little from a 24h preflight cache
)

# --- DNS-rebinding / Host-header guard (release 0.1 blocker) ----------------- #
# A hostile website can point its OWN domain's DNS at 127.0.0.1 (DNS rebinding) so
# the victim's browser sends same-origin requests to this loopback API — bypassing
# CORS entirely, since the browser believes it is talking to attacker.example. The
# reliable defence is the Host header: a rebound request carries the ATTACKER's
# hostname, never localhost. Reject any request whose Host (port stripped) is not a
# loopback name; OO_ALLOWED_HOSTS (comma-separated hostnames) is the explicit escape
# hatch for LAN self-hosters who serve the app under another name.
_LOOPBACK_HOST_NAMES = {"127.0.0.1", "localhost", "::1", "[::1]"}
# Nothing else is served by default: NOT ``testserver``, the name Starlette's TestClient stamps on every request. A single-label name
# that no one owns can be answered by whoever answers first on a LAN (LLMNR, NetBIOS: name resolution that is not DNS), so a same-LAN
# attacker could answer ``testserver``, lure the user to ``http://testserver:8000`` and rebind it to 127.0.0.1: the page would be
# same-origin with this API and pass every Host check (audit 0.5.0, R226; read from the code, not reproduced). The test suite lists the
# name itself through ``OO_ALLOWED_HOSTS`` in ``tests/conftest.py``; the two in-process operator tools (``src/testing/scale_bench.py``,
# ``scripts/perf_harness.py``) build their client on a loopback base URL.


def _host_without_port(host_header: str) -> str:
    """The Host header's hostname, lowercased, with any :port stripped.

    Bracketed IPv6 (``[::1]:8000``) keeps its brackets; a value with several
    colons and no brackets is a raw IPv6 literal, returned whole (stripping the
    last segment would mangle it).
    """
    value = host_header.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[: end + 1] if end != -1 else value
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def _operator_hosts() -> set[str]:
    """The OO_ALLOWED_HOSTS entries (hostnames, no port; an IPv6 literal is written with its brackets, as the Host guard
    reads a bracketed Host header).

    Read per-request (a few strings — negligible) so tests and operators can change the env without re-importing the app.
    """
    return {entry.strip().lower() for entry in os.getenv("OO_ALLOWED_HOSTS", "").split(",") if entry.strip()}


def _allowed_hosts() -> set[str]:
    """The names the Host guard serves, and the names an Origin or Referer may carry: the loopback defaults and the operator's entries."""
    return _LOOPBACK_HOST_NAMES | _operator_hosts()


def _source_label(name: str | None, domain: str | None) -> str:
    """The shown name of a source (row 71): see :func:`src.catalog.qid_labels.source_label`, imported when used."""
    from src.catalog.qid_labels import source_label

    return source_label(name, domain)


@app.middleware("http")
async def _host_header_guard(request: Request, call_next):
    if _host_without_port(request.headers.get("host", "")) not in _allowed_hosts():
        # 421 Misdirected Request: the request was directed at a server name this
        # loopback API does not serve — the DNS-rebinding signature.
        return JSONResponse(
            status_code=421,
            content={
                "detail": (
                    "Refused: the Host header does not name this loopback API "
                    "(DNS-rebinding guard; set OO_ALLOWED_HOSTS to serve other names)."
                )
            },
        )
    return await call_next(request)


# --- CSRF (S-003) + security headers (S-006) -------------------------------- #
# No auth + a loopback API means a web page the user merely visits could POST to
# 127.0.0.1:8000 (a "simple request" needs no CORS preflight). We reject any
# state-changing request whose Origin/Referer does not name THIS server (the same
# host AND the same port as the Host header), and we attach defensive headers (a
# CSP backstop, anti-clickjacking, nosniff) to every response. The swagger docs (/docs, /redoc), when OO_API_DOCS=1 brings them
# back, load assets from a CDN, so then (and only then) they are exempt from the strict CSP (they render no ingested content).
_STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}
from src.api import (
    action_token as _action_token,  # noqa: E402  row 1078 (R1037): the token every state-changing request carries
)

_DEFAULT_PORTS = {"http": 80, "https": 443}
_CSP = (
    "default-src 'self'; "
    # No 'unsafe-inline' for script (0.5 row I, Q1127 = a): every inline handler became a
    # data-on-* binding run by /static/oo-on.js and every inline script block a file, both held at
    # zero by tests/test_inline_handler_ratchet.py. style-src keeps it: that was not ruled.
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
# Empty by default: with the pages off there is nothing to exempt. /openapi.json is plain JSON and takes the strict CSP either
# way (Swagger fetches it by XHR, which a response header on the JSON does not block).
_CSP_EXEMPT_PREFIXES: tuple[str, ...] = ("/docs", "/redoc") if _API_DOCS_ON else ()


def _origin_parts(value: str | None) -> tuple[str, int] | None:
    """The (hostname, effective port) an Origin or Referer value names, or ``None`` when it names no http(s) server.

    The port is the explicit one, or the scheme's default (80 / 443); a port that is not a number in range, a scheme
    other than http(s) (``file:``, ``data:``, ``about:``, an extension's own scheme) and a value with no hostname
    (``null``) all give ``None``, which the caller refuses."""
    if not value:
        return None
    from urllib.parse import urlparse

    try:
        parsed = urlparse(value)
        name, port = parsed.hostname, parsed.port
    except ValueError:  # urlparse raises it for a port that is not a number in range, and for a bracket it cannot close
        return None
    default = _DEFAULT_PORTS.get(parsed.scheme.lower())
    if name is None or default is None:
        return None
    return name, default if port is None else port


def _host_header_parts(host_header: str, scheme: str) -> tuple[str, int] | None:
    """The (hostname, effective port) the Host header names, with the port defaulting by the scheme the request arrived on.

    The hostname has no brackets (``urlparse`` strips them from an Origin, so both sides are read the same way); ``None``
    when the port is empty or not a number in range."""
    value = host_header.strip().lower()
    name = _host_without_port(value).strip("[]")
    if value.startswith("["):
        rest = value[value.find("]") + 1 :] if "]" in value else ""
    elif value.count(":") == 1:
        rest = ":" + value.rsplit(":", 1)[1]
    else:
        rest = ""  # no port, or a raw IPv6 literal (which has none)
    if not rest:
        return name, _DEFAULT_PORTS.get(scheme.lower(), 80)
    digits = rest[1:] if rest.startswith(":") else ""
    # five digits at most: ``int()`` of a longer run is slow, and past 4,300 digits it raises (a 500 from a security middleware)
    if not (digits.isascii() and digits.isdigit() and len(digits) <= 5 and 0 < int(digits) < 65536):
        return None
    return name, int(digits)


def _foreign_origin(request: Request, sent: str) -> bool:
    """True when the Origin (or Referer) value ``sent`` does not name THIS server.

    A browser tells apart two pages by (scheme, host, port); checking the hostname alone let any other loopback web app
    (a dev server, a notebook, another local UI on ``localhost:9999``) post here with a loopback Origin (audit 0.5.0
    A-001). So the hostname AND the effective port must be the Host header's, and the hostname one this server answers to
    (``_allowed_hosts``: the loopback names and ``OO_ALLOWED_HOSTS``, so a LAN self-hoster who serves the app under another
    name is not refused at their own UI, A-017). This middleware is the OUTER one: it runs before the DNS-rebinding guard
    and does not rely on it, which is why the hostname is checked here and not assumed. The scheme is not compared: the
    Host header carries none, and a port that differs is what tells two servers apart."""
    origin = _origin_parts(sent)
    here = _host_header_parts(request.headers.get("host", ""), request.url.scheme)
    if origin is None or here is None:
        return True
    name = origin[0]
    hosts = _allowed_hosts()
    # the Host guard reads a bracketed IPv6 Host header whole (``[fe80::1]``), urlparse strips the brackets: take either spelling
    listed = name in hosts or (":" in name and f"[{name}]" in hosts)
    return origin != here or not listed


#: Row 1025 (R1020): the paths outside /static/ a browser may keep in its cache, each with the reason it holds no user
#: content. Every other response is sent ``Cache-Control: no-store`` by csrf_and_security_headers. A path is added here
#: only with tests/test_no_store_row1025.py changed in the same commit.
_BROWSER_CACHE_ALLOWED_PATHS: dict[str, str] = {
    "/favicon.ico": "the app's icon, the same bytes for every install",
}
#: The header for the answers made OUTSIDE csrf_and_security_headers (the catch-all error handler, the lock gate, the serving
#: gate): they set it themselves. Row 1025 (R1020).
_NO_STORE: dict[str, str] = {"Cache-Control": "no-store"}


@app.middleware("http")
async def csrf_and_security_headers(request: Request, call_next):
    # CSRF: a cross-origin browser request to a state-changing endpoint carries an
    # Origin (or at least a Referer); if present and not THIS server (the same host and the
    # same port as the Host header), refuse. Requests with no Origin/Referer (CLI,
    # same-origin server-side) pass this first check, and then need the per-start token like every other (row 1078).
    if request.method in _STATE_CHANGING:
        from src.ingest import note_request_arrival

        note_request_arrival()  # row 1337: a request to go online that then waits loses to an airplane press made meanwhile
        # A header that is PRESENT but names no host is a browser telling us it will not say where the request came
        # from: ``Origin: null`` (a sandboxed iframe, a ``file://`` page, a redirect across origins) parses to no
        # hostname, and the old test (``host is not None``) read that as "no Origin sent" and let it through. Only an
        # ABSENT header (a CLI, a server-side caller) passes this check (the token, below, is still required); the Origin, when sent, decides alone, so a loopback
        # Referer cannot vouch for an Origin that is not loopback.
        # A native <form method=post> navigation sends ``Origin: null`` and is refused too: the app's own UI posts with
        # fetch (a real Origin) and has no POST form, so a future one must use fetch.
        sent = request.headers.get("origin")
        if sent is None:
            sent = request.headers.get("referer")
        if sent is not None and _foreign_origin(request, sent):
            return JSONResponse(
                status_code=403,
                content={"detail": "Cross-origin state-changing request refused (loopback only)."},
                headers=_NO_STORE,  # returned before the header below is set (row 1025)
            )
        # Row 1078 (R1037): and every state-changing request, on every route, carries the per-start token
        # (src/api/action_token.py). A request with no Origin used to pass on that alone, and a page the user merely visits
        # can make one (a no-cors fetch, a navigation that strips it): it cannot read the token, so it is refused here,
        # before any route runs. Checked in this one place, for every path, so a new route cannot skip it; there is no
        # exemption list (tests/test_action_token_every_route_row1078.py). The app's pages add it (/static/oo-token.js); a
        # program on this computer reads it from GET /api/legal/action-token first (docs/QUICKSTART.md).
        if not _action_token.token_matches(request):
            return JSONResponse(
                status_code=403,
                content={"detail": _action_token.MISSING},
                headers={**_NO_STORE, _action_token.REFUSED_HEADER: "1"},
            )
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if not request.url.path.startswith(_CSP_EXEMPT_PREFIXES):
        response.headers.setdefault("Content-Security-Policy", _CSP)
    if request.url.path.startswith("/static/"):
        # Audit 2026-09-08 finding (b): StaticFiles already sends Last-Modified + a
        # strong ETag, but with NO Cache-Control at all a browser is free to fall
        # back to HEURISTIC freshness (RFC 7234 §4.2.2 — e.g. serving straight from
        # cache with no revalidation request at all for a while), which can mean an
        # UPGRADED file being served stale with no check whatsoever. `no-cache` (which,
        # despite the name, still permits caching the bytes) forces revalidation on
        # every request instead: the browser must send `If-None-Match`, so a rebuilt
        # asset's new ETag is caught on the very next load (a fast 304 when it hasn't
        # changed). This is strictly safer than today's unspecified default, never
        # riskier — it cannot cause a post-upgrade stale-serve, only save the repeat
        # full download when nothing changed — so it is added app-wide for /static/
        # rather than left to browser heuristics.
        response.headers.setdefault("Cache-Control", "no-cache")
    elif request.url.path not in _BROWSER_CACHE_ALLOWED_PATHS:
        # Row 1025 (R1020): everything else (every /api/* answer, the reader and article pages, the app's own pages) may
        # carry article text, search results or queries, and a browser keeps what it caches on disk in plaintext, outside
        # the encrypted corpus and beyond the panic wipe. So no response outside /static/ is kept: set here for all of
        # them, OVER whatever a route set, so a new route cannot opt out by setting its own header. The only exceptions
        # are listed in _BROWSER_CACHE_ALLOWED_PATHS, each with its reason (tests/test_no_store_row1025.py pins the list).
        response.headers["Cache-Control"] = "no-store"
    return response


# Wire every API router (after the app + middleware exist). See _wiring.py.
wire(app)


# General health check endpoint
@app.get("/api/health")
async def health_check():
    """Check API health status.

    R805 (d): after an erase in this process the answer stays a 200 (the launcher reads any other as "no server" and would start a
    second one, which would make the data folder again) and says so plainly: ``data_erased`` with the restart words. It reads no file."""
    from src.paths import data_dir_path, erased_folder_of

    out: dict[str, object] = {
        "status": "healthy",
        "version": APP_VERSION,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    try:
        erased = erased_folder_of(data_dir_path())
    except Exception:  # noqa: BLE001 - health never fails on this question
        erased = False
    if erased:
        out.update(status="data-erased", data_erased=True, detail=ERASED_WORDS)
    if _opening_gate_closed():
        # Row 1076: still a 200 (a launcher reads any other answer as "no server"), saying the store is being opened.
        out["opening"] = True
        out["opening_failed"] = _boot_open_state == "failed"
        out["status"] = "open-failed" if out["opening_failed"] else "opening"
    try:
        from src.database.segment_open import current_status

        segments = current_status()
    except Exception:  # noqa: BLE001 - health never fails on this question
        segments = None
    if segments and (segments.get("total") or segments.get("registry") in ("unreadable", "starting")):
        # R826 stage 2: "N of M segments" open, and each unavailable one by number and reason code; a registry that could
        # not be read says so (total null), never 0; so does one still starting (row 1084). Absent for a corpus with no segment
        # file (every corpus today).
        out["segments"] = segments
    try:
        from src.utils.log_query_scrub import STATE as _log_scrub

        if _log_scrub.get("left"):
            # Row 1237 (R1111): past search text could not be removed from these api log files; said, never claimed done.
            out["api_log_query_text_left"] = list(_log_scrub["left"])
    except Exception:  # noqa: BLE001 - health never fails on this question
        pass
    try:
        from src.utils.log_typed_scrub import STATE as _typed_scrub

        if _typed_scrub.get("left"):
            # Row 1241 (R1131): past typed text could not be removed from these log files; said, never claimed done.
            out["log_typed_text_left"] = list(_typed_scrub["left"])
    except Exception:  # noqa: BLE001 - health never fails on this question
        pass
    return out


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> RedirectResponse:
    """Serve the brand mark (the eye — UI invariant #5) for the browser's default
    root ``/favicon.ico`` request, so pages that declare no ``<link rel=icon>``
    (and bare fetches) get the icon instead of a 404. ``/favicon`` is already
    allowed while the store is locked, and so is ``/static/`` — the redirect
    target — so this works on the unlock screen too."""
    return RedirectResponse(url="/static/favicon.svg", status_code=308)


# REMOVED 2026-08-04: the root-scoped service-worker route.
#
# It served /static/sw.js at "/" with `Service-Worker-Allowed: /` to grant the
# worker origin-wide scope, documented as enabling "full offline navigation of
# the app". Three things made that untrue at once, and the tests around it were
# green throughout:
#
#   * nothing ever registered it. sw-register.js registers "/static/sw.js" --
#     the scope-capped path -- so the header was never fetched;
#   * the worker declines "/" anyway. sw.js's fetch guard returns early for any
#     path outside /static/, with the comment "never /api, /metrics, or '/'".
#     So even registered at root it would not have served the document;
#   * the app is served from loopback. If the backend is down there is no app,
#     and a cached shell that renders while every API call fails is worse than
#     an honest browser error.
#
# The remaining /static-scoped worker is self-consistent: it caches shell assets
# and says so. Whether it earns its keep at all is a separate question.
# Serve static files (HTML5 frontend). Register the JS/CSS MIME types explicitly so
# the externalised /static/app.js + app.css are served as text/javascript & text/css
# on EVERY platform: StaticFiles falls back to the OS registry otherwise, and Windows
# can map .js to "text/jscript" (PR H decomposition relies on correct script serving).
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")
app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).parent.parent / "static"), html=True),
    name="static",
)


# The passphrase gate (PR-E): while the store is locked/fresh, only the unlock
# flow is reachable; every other API answers 503 {"locked": true} and the
# Console redirects itself to /unlock. A plaintext store never hits this.
@app.middleware("http")
async def _lock_gate(request: Request, call_next):
    from src.api.unlock import LOCKED_STATES, allowed_while_locked, app_lock_state

    # Read ONCE: the allowlist depends on WHICH locked state this is (the first-launch
    # data-location step answers at `fresh` only), and two reads could disagree.
    state = app_lock_state()
    if state in LOCKED_STATES:
        path = request.url.path
        if path == "/" or path == "/index.html":
            return RedirectResponse(url="/unlock", status_code=307, headers=_NO_STORE)  # outside the headers middleware (row 1025)
        if not allowed_while_locked(path, state):
            return JSONResponse(
                status_code=503,
                content={"detail": "the database is locked: unlock it first", "locked": True},
                headers=_NO_STORE,  # outside the headers middleware (row 1025)
            )
    return await call_next(request)


# Row 1076: while a real launch opens an unlocked store in the background, only what a locked store serves answers (the page, its
# progress poll, health, the panic wipe and uninstall) plus the startup progress; "/" goes to the page that shows the progress and
# enters the app when the store is queryable. Every other request answers 503 ``{"opening": true}``, never a half-opened store.
@app.middleware("http")
async def _opening_gate(request: Request, call_next):
    if _opening_gate_closed():
        from src.api.unlock import allowed_while_locked

        path = request.url.path
        if path == "/" or path == "/index.html":
            # The query (a deep link such as ``?corpus=``) rides along: the progress view enters "/" with it once the store is open.
            query = request.url.query
            return RedirectResponse(url="/unlock" + (f"?{query}" if query else ""), status_code=307,
                                    headers=_NO_STORE)  # outside the headers middleware (row 1025)
        # The app's own stop answers too (the power button, the TUI's "Stop app"): it needs no open store, and the shutdown waits for
        # the open (``_stop_background_open``).
        if not (path in ("/api/system/startup-status", "/api/system/shutdown") or allowed_while_locked(path, "locked")):
            failed = _boot_open_state == "failed"
            return JSONResponse(
                status_code=503,
                content={"detail": OPENING_FAILED_WORDS if failed else OPENING_WORDS, "opening": True, "failed": failed},
                headers=_NO_STORE,
            )
    return await call_next(request)


@app.get("/unlock", response_class=HTMLResponse, include_in_schema=False)
async def unlock_page():
    """The passphrase gate page (also reachable unlocked: it then offers /)."""
    page = Path(__file__).parent.parent / "static" / "unlock.html"
    return HTMLResponse(content=page.read_text(encoding="utf-8"), status_code=200)


# Middleware for Prometheus metrics
@app.middleware("http")
async def monitor_requests(request: Request, call_next):
    # What the DIAGNOSTICS may name (``src/monitoring/request_label.py``): a standard method and the route's template, never the
    # raw path (whoever calls typed it, and a locked app holds no key to scrub it with).
    from src.monitoring.request_label import UNMATCHED_ROUTE, safe_method, safe_route

    diag_method = safe_method(request.method)

    ACTIVE_REQUESTS.inc()
    start_time = time.time()

    # Recursive-augmentation log #2: track this request as in-flight so the event-loop
    # watchdog can name what was running when the loop stalled. Route TEMPLATE keying
    # (available after routing, below) — here we just stamp the start. Best-effort.
    req_id = id(request)
    try:
        from src.monitoring import latency as _lat

        _lat.note_start(req_id, f"{diag_method} {UNMATCHED_ROUTE}", scope=request.scope, method=diag_method)
        _lat.note_received(request.scope)
    except Exception:  # noqa: BLE001 - instrumentation must never affect the request
        _lat = None  # type: ignore[assignment]

    # Name the route for the pool's checkout listener (src/database/pool_watch.py): the
    # endpoint runs in a task started after this set, and anyio copies the context into
    # its worker thread, so a connection a request takes is listed under its route.
    try:
        from src.database import pool_watch as _pool_watch

        _ep_token = _pool_watch.set_endpoint(
            f"{diag_method} {UNMATCHED_ROUTE}", method=diag_method, scope=request.scope
        )
    except Exception:  # noqa: BLE001 - instrumentation must never affect the request
        _pool_watch = None  # type: ignore[assignment]
        _ep_token = None

    try:
        try:
            response = await call_next(request)
        finally:
            if _pool_watch is not None and _ep_token is not None:
                _pool_watch.reset_endpoint(_ep_token)
    except Exception as e:
        ACTIVE_REQUESTS.dec()
        if _lat is not None:
            try:
                _lat.record(req_id, f"{diag_method} {safe_route(request.scope)}", 500, (time.time() - start_time) * 1000.0)
            except Exception:  # noqa: BLE001
                pass
        raise e

    process_time = time.time() - start_time
    status_code = response.status_code

    # The route template and a standard method label the metrics too: the bundle carries the histogram (``diagnostics/performance.py``),
    # and a raw path is whatever the caller typed (and an unbounded set of label values).
    REQUEST_COUNT.labels(method=diag_method, endpoint=safe_route(request.scope), http_status=status_code).inc()
    REQUEST_LATENCY.labels(method=diag_method, endpoint=safe_route(request.scope)).observe(process_time)
    ACTIVE_REQUESTS.dec()

    # Per-route latency percentiles (log #2). Key by the ROUTE TEMPLATE when routing
    # resolved one (so /api/articles/123/view aggregates under /api/articles/{id}/view),
    # else a fixed label (never the raw path). Best-effort; never affects the response.
    if _lat is not None:
        try:
            _lat.record(req_id, f"{diag_method} {safe_route(request.scope)}", status_code, process_time * 1000.0)
        except Exception:  # noqa: BLE001
            pass

    # Diagnostics: record every error RESPONSE (4xx/5xx) into the downloadable debug
    # bundle's rolling log. This middleware is the one place that sees the final status
    # for EVERY response — including a 404 on an unmatched route (which logs nothing) —
    # so "every error code is in the diagnostic log" becomes literally true. Best-effort;
    # throttled per (method, path, status); kept out of the problem/lock counts.
    if status_code >= 400:
        try:
            from src.monitoring.errorlog import note_http_error

            note_http_error(diag_method, safe_route(request.scope), status_code)
        except Exception:  # noqa: BLE001 - diagnostics must never affect the response
            pass

    return response


# --- Response compression (audit 2026-09-08 finding b) ---------------------- #
# No middleware compressed anything before this: `curl -H 'Accept-Encoding: gzip'`
# against a static JS bundle came back with no `Content-Encoding` at all, so every
# cold load shipped the full uncompressed bytes (measured: app-map.js -71.0%,
# app-core.js -67.5%, index.html -72.8% under plain `gzip -9`). Starlette's own
# GZipMiddleware, added LAST here (it must be registered after every other
# `app.add_middleware`/`@app.middleware("http")` call above so it ends up the
# OUTERMOST layer — Starlette wraps the stack such that the most-recently-added
# middleware is closest to the client — so it compresses the final response body,
# including the CORS/security/rate-limit headers those inner layers already added,
# rather than something an inner layer might re-serialize). `minimum_size=500`
# (Starlette's own default, named here for clarity) skips compressing tiny JSON
# replies where gzip's own framing overhead would net negative; it still transparently
# no-ops when the client sent no `Accept-Encoding: gzip` (curl without it, or any
# client that doesn't want it) and for responses already declaring another encoding.
# --- The serving gate (R644, R649) ------------------------------------------- #
# The lifespan's loop check (R642) and the airplane guard it arms run only when the
# server runs the app's lifespan. ``uvicorn --lifespan off``, or this app MOUNTED
# inside another ASGI app (Starlette runs no lifespan for a mount), skip both and
# would serve with no network guard at all. So every request is refused with a fixed
# 503 until both facts hold. R649: a pure ASGI middleware, so a websocket scope meets
# it too (``@app.middleware("http")`` sees HTTP only, and a websocket route added
# later would have gone round it), and nothing is latched: both facts are read on
# every request, so a guard taken out later closes the gate again, whether by its
# uninstall or by a real socket call written back over a patched one. Only a lifespan
# scope passes ungated: any other type, a future one included, is refused (security
# read A on #1901). The cost is a few flag and attribute reads, one get_running_loop()
# and a module-name read.
class _ServingGate:
    def __init__(self, inner):  # type: ignore[no-untyped-def]
        self.inner = inner

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        global _serving_gate_logged, _serving_check_failure_logged
        kind = scope.get("type")
        if kind != "lifespan" and not _serving_gate_open():
            if not _serving_gate_logged:  # once per closing: a closed gate refuses every request, and the log says so once, not per request
                _serving_gate_logged = True
                logger.error(SERVING_GATE_REFUSAL)
            if kind == "http":
                await JSONResponse(status_code=503, content={"detail": SERVING_GATE_REFUSAL}, headers=_NO_STORE)(scope, receive, send)
            elif kind == "websocket":
                # Closed before it is accepted: the server answers the handshake with a refusal (403), and no frame is exchanged.
                await receive()  # the websocket.connect event, which the protocol hands the app first
                await send({"type": "websocket.close", "code": 1013, "reason": "airplane mode's network guard is not in place"})
            return  # any other scope type reaches nothing
        if _serving_gate_logged and kind != "lifespan":
            _serving_gate_logged = False  # open again: a later closing logs its own line (security read B on #1901)
            _serving_check_failure_logged = False  # and a later failing check its own class (security read A on R653)
        await self.inner(scope, receive, send)


# Row 798: outside every http middleware (they end a body cleanly when the route below them stops), so a stalled
# diagnostics export is cut visibly: the connection closes without the end of the body. Pure ASGI; inside the gate.
app.add_middleware(ExportCutLayer)
app.add_middleware(_ServingGate)
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(request: Request, exc: RequestValidationError):
    """FastAPI's own 422 answers with ``errors()`` whole, and each error carries ``input``: the value that failed,
    which for a request body is the BODY, so a route that takes a passphrase (unlock, create-db, encrypt, backup,
    release run) sent it back in the response the moment any field was missing. The UI reads only ``msg``
    (``_apiErrorMessage``), so ``input`` and ``ctx`` (which can hold the validator's own exception) are dropped
    for every route and the error keeps what names the fault: ``type``, ``loc``, ``msg``. Nothing writes the
    request or response body anywhere else (no middleware or logger reads it), so this is the one place it left."""
    errors = [
        {"type": str(item.get("type", "")), "loc": list(item.get("loc", ())), "msg": scrubbed(str(item.get("msg", "")))}
        for item in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


# Rate limit exceeded handler
@app.exception_handler(RateLimitExceeded)
async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded):
    from src.monitoring.request_label import safe_client, safe_method, safe_route

    logger.warning(f"Rate limit exceeded for {safe_client(get_remote_address(request))}: {safe_method(request.method)} {safe_route(request.scope)}")
    REQUEST_COUNT.labels(method=safe_method(request.method), endpoint=safe_route(request.scope), http_status=429).inc()
    # slowapi's RateLimitExceeded does not expose a public `retry_after`, AND
    # slowapi's own auto-header-injection (`Limiter._inject_headers`, which would
    # otherwise add this) never runs on this path: SlowAPIMiddleware.dispatch returns
    # the exception handler's response DIRECTLY when a limit fails, skipping the
    # `_inject_headers` call it makes on the success path (see
    # slowapi/middleware.py::SlowAPIMiddleware.dispatch) — so a client got a 429 with
    # nothing to back off against (audit 2026-09-08 finding c; heavy.py's own 429 already
    # sets Retry-After for its unrelated busy-retry case). Rather than fabricate a
    # number, read the SAME state slowapi's internals already recorded for exactly this
    # purpose: `Limiter.__evaluate_limits` stamps `request.state.view_rate_limit` to
    # `(the failed RateLimitItem, its identifier args)` immediately before raising, and
    # `limiter.limiter.get_window_stats(*that)` (the exact call `_inject_headers` itself
    # would have made) returns the real expiry of THIS caller's THIS window — never a
    # policy change, just exposing the limiter's own already-computed answer.
    retry_after = getattr(exc, "retry_after", None)
    view_limit = getattr(request.state, "view_rate_limit", None)
    if retry_after is None and view_limit:
        try:
            reset_at, _remaining = limiter.limiter.get_window_stats(view_limit[0], *view_limit[1])
            retry_after = max(1, int(reset_at - time.time()) + 1)
        except Exception:  # noqa: BLE001 - fall through to the coarser fallback below
            retry_after = None
    if retry_after is None:
        # Last-resort fallback (state unavailable for some reason): the limit's own
        # window length (e.g. "100/hour" -> 3600) is always a safe, honest, non-fabricated
        # upper bound on how long this caller must wait — never shorter than the truth.
        #
        # `exc.limit` is typed `Limit | None`, and the None case is real rather than
        # theoretical: slowapi constructs RateLimitExceeded from the limit that failed,
        # but nothing in its signature guarantees one. Checked explicitly instead of
        # leaning on the `except` below, because a bare AttributeError swallowed there
        # is indistinguishable from a genuine failure to read the window — and this
        # branch's whole job is to be the honest last answer.
        limit = getattr(exc, "limit", None)
        item = getattr(limit, "limit", None) if limit is not None else None
        if item is not None:
            try:
                retry_after = item.get_expiry()
            except Exception:  # noqa: BLE001 - no header at all, never crash the handler
                retry_after = None
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests. Please try again later."},
        headers=headers,
    )


@app.exception_handler(StoreReplacedError)
async def store_replaced_handler(request: Request, refused: StoreReplacedError):
    """Row 148: a save through a custody or lane connection whose file was replaced (encrypted) since it was opened, refused with
    nothing written. A 409 with the fixed words (keyed in every locale), never a 500: the operator does it again."""
    return JSONResponse(status_code=409, content={"detail": REPLACED_WORDS})


@app.exception_handler(LaneSwapping)
async def lane_swapping_handler(request: Request, refused: LaneSwapping):
    """Row 264: a request that met a separate store's switch for its rebuilt copy (R702 part 2) and waited past ``SWAP_WAIT_S``:
    nothing was opened, so nothing was read or saved. A 409 with the fixed words (keyed in every locale) and no traceback, never the
    catch-all's 500: it is a refusal the operator answers by doing it again, as :class:`StoreReplacedError`'s is."""
    logger.info("a request met a store switch and was refused (%s)", type(refused).__name__)
    return JSONResponse(status_code=409, content={"detail": SWAPPING_WORDS})


@app.exception_handler(DataFolderErased)
async def data_folder_erased_handler(request: Request, refused: DataFolderErased):
    """R802: a request that met the erase's latch (the data folder was erased in this process; nothing reads it as a store or writes
    into it again until a restart). A 503 with the fixed words (keyed in every locale) and no traceback, never the catch-all's 500."""
    return JSONResponse(status_code=503, content={"detail": ERASED_WORDS})


@app.exception_handler(StateFileUnavailable)
async def state_file_unavailable_handler(request: Request, refused: StateFileUnavailable):
    """Row 1028 (R1024): a change to one of the user's small state files (annotations, collapses, dismissed cards, dismissal reasons) refused
    with nothing written, because the file could not be read just now or was damaged and could not be moved aside. A 503 with the fixed words
    (keyed in every locale), never the catch-all's 500: the user does it again."""
    logger.info("a state file change was refused: the file could not be read (%s)", type(refused).__name__)
    return JSONResponse(status_code=503, content={"detail": STATE_BUSY_WORDS})


@app.exception_handler(KvWriteRefused)
async def settings_write_refused_handler(request: Request, refused: KvWriteRefused):
    """A settings save refused, with nothing written, because a restore is switching the corpus file: a 503 whose JSON ``detail`` the
    UI shows as for any refused save (its text is fixed and carries nothing from the engine).

    ``Retry-After`` is sent only when the refusal carries a figure (``refused.retry_after_s``): a save refused at once during a restore's hold,
    where the figure is made from the live file's size (see ``kv_store.RETRY_AFTER_BASE_S``). A save that waited the full ``KV_WRITE_WAIT_S``
    (30 s; that is its own wait, not a measurement of anything) gets none, and neither does a stuck settings lock (:class:`KvLockStuck`), which
    clears only with a restart: no header can promise a retry there. No client reads this header on a 503 today (``app-core.js`` reads it for a
    429 only), so it changes nothing a user sees."""
    headers = {} if refused.retry_after_s is None else {"Retry-After": str(refused.retry_after_s)}
    return JSONResponse(status_code=503, content={"detail": http_detail(refused)}, headers=headers)


#: The longest ``detail`` the catch-all 500 answers with (R653), the job status's own limit (``src/jobs/background.py``).
UNHANDLED_DETAIL_LIMIT = 300


async def unhandled_exception_handler(request: Request, exc: Exception):
    """Never return a bare plain-text 500. The SPA calls res.json() on EVERY
    response (errors included), so Starlette's default plain-text 500 makes the UI
    report only "JSON.parse: unexpected character at line 1 column 1", masking the
    real cause (field test 2026-06-19 P0-3: an OLD backup's restore-preview surfaced
    exactly this). Return a JSON {detail} for all otherwise-unhandled errors so the
    UI can show the real message. Local single-user app: the operator IS the user, so
    the message is included to aid debugging (no untrusted clients).

    THE PASSPHRASE (2026-10-06). An engine's error can quote the statement that held the key, and this handler writes
    the exception's text twice, to the log and to the caller. Both go through ``secret_scrub``, which takes out every
    passphrase the process holds (``secret_scrub.held_passphrases``) without being handed one: the log as ``log_failure``
    writes it (the exception's own line, then the traceback as scrubbed text), the response as ``scrubbed``; and when the scrub
    itself cannot run, or cannot read what the process holds, nothing the exception said is written. Stays outside, in
    docs/ledger/OPEN_QUEUE.md: the server logs the exception once more itself, as the middleware re-raises it after this
    handler has answered, and a passphrase that is typed into the request being served (the unlock screen's) is not held yet,
    so this handler does not know it: the routes that take one convert what escapes them (``secret_scrub.scrub_and_reraise``)."""
    try:
        from src.monitoring.request_label import request_phrase

        what = scrubbed(f"unhandled error on {request_phrase(request.method, request.scope)}")
        log_failure(logger, what, exc)
        note = unicode_note(exc)  # a UnicodeError names a character and its offset: the class and a fixed note instead
        if note is not None:
            detail = f"internal error: {note}"
        elif is_driver_text(exc):
            # R140: a database driver's error, or a wrapper quoting one, is its class only (http_detail); the branch below keeps
            # the words of every other exception, with this handler's own fail-closed withheld sentence.
            detail = http_detail(exc, "internal error: ")
        else:
            detail = scrubbed(
                f"internal error: {exc}",
                withheld="internal error (its text is withheld: the scrub could not run, or could not take a passphrase out of it)",
            )
    except Exception:  # noqa: BLE001 - the scrub could not run: the class of the failure is all that is written
        logger.error("unhandled error (%s): its text is withheld, the scrub could not run", type(exc).__name__)
        detail = "internal error (its text is withheld: the scrub could not run)"
    if len(detail) > UNHANDLED_DETAIL_LIMIT:
        # R653: cut AFTER the scrub (a passphrase is taken out whole first), so no exception text, a mail server's megabyte-long
        # greeting line included, makes an unbounded response; the job path's own errors are cut at the same length.
        detail = detail[: UNHANDLED_DETAIL_LIMIT - 1] + "…"
    try:
        from src.monitoring.request_label import safe_method, safe_route

        REQUEST_COUNT.labels(
            method=safe_method(request.method), endpoint=safe_route(request.scope), http_status=500
        ).inc()
    except Exception:  # noqa: BLE001 - metrics must never mask the original error
        pass
    return JSONResponse(status_code=500, content={"detail": detail})


@app.exception_handler(Exception)
async def _unhandled_exception_no_store(request: Request, exc: Exception):
    """Row 1025 (R1020): the catch-all 500 is made outside every middleware (Starlette's ServerErrorMiddleware), and its
    text can quote what the request carried, so it is sent no-store here, on the answer unhandled_exception_handler made."""
    response = await unhandled_exception_handler(request, exc)
    response.headers["Cache-Control"] = "no-store"
    return response


def _validate_date(value: str | None, field_name: str) -> None:
    """Raise HTTP 400 if `value` is set but not an ISO date (YYYY-MM-DD)."""
    if value:
        try:
            datetime.fromisoformat(value)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid {field_name} format. Use YYYY-MM-DD.",
            ) from None


def _provenance_sources(session, provenance: str) -> list[int]:
    """The sources that decide the class ``provenance``: those of it, or for ``web`` those of every OTHER class.

    ``provenance_of`` classifies, as it does for the label each listed article carries, so the filter and the label
    cannot disagree (row 1335: "Cited sources", law and hazard matched no branch here, so the filter was dropped and
    the list showed every article). The query only leaves out rows that are plainly web; it is wider than the classes
    on purpose (any ``.local`` name, any type containing a class word, any character outside plain ASCII).
    """
    from sqlalchemy import or_

    from src.catalog.provenance import WEB

    maybe = or_(
        Source.domain.ilike("%wikipedia.org%"), Source.domain.ilike("%.local%"),
        *(Source.source_type.ilike(f"%{word}%") for word in ("statistics", "cited", "law", "legal", "ip", "hazard")),
        Source.domain.op("GLOB")("*[^ -~]*"), Source.source_type.op("GLOB")("*[^ -~]*"),
    )
    classes = ((sid, provenance_of(domain, kind))
               for sid, domain, kind in session.query(Source.id, Source.domain, Source.source_type).filter(maybe))
    return [sid for sid, cls in classes if (cls != WEB if provenance == WEB else cls == provenance)]


def _provenance_filter(session, provenance: str):
    """A SQLAlchemy condition on Article for one content-provenance class.

    A source-level filter: it never reads the encrypted article rows (no codec-column-order decrypt trap). ``web`` is
    every source that is none of the other classes, plus source-less articles (``provenance_of(None) == "web"``).
    """
    import json

    from sqlalchemy import func, or_, select

    from src.catalog.provenance import WEB

    # one bound JSON value, not one bind per source: the cited class alone can pass SQLite's bind limit
    ids = select(func.json_each(json.dumps(_provenance_sources(session, provenance))).table_valued("value").c.value)
    if provenance == WEB:
        return or_(Article.source_id.is_(None), Article.source_id.notin_(ids))
    return Article.source_id.in_(ids)


def _structured_filters(
    session,
    *,
    source: str | None,
    start_date: str | None,
    end_date: str | None,
    language: str | None,
    tags: str | None,
    provenance: str | None = None,
    source_type: str | None = None,
) -> list:
    """Build the non-text SQLAlchemy filter conditions.

    All values are bound as parameters by SQLAlchemy -- no string interpolation
    into SQL. Date strings are pre-validated by the caller.
    """
    from sqlalchemy import false, func, or_

    filters: list = []

    if provenance:
        filters.append(_provenance_filter(session, provenance))

    if source_type:
        # Slice by the raw content-provenance CHANNEL asserted on the source
        # (news/newsletter/wiki/statistics/law/market/discovery/...). Source-level, so
        # it never reads the encrypted article rows (same pattern as _provenance_filter):
        # resolve the matching source ids, then Article.source_id.in_(...). Normalised
        # (trim+lower; NULL/blank -> the reserved "untyped" bucket) IDENTICALLY to
        # queries.source_type_facets, so clicking a facet returns exactly its count. An
        # unknown value narrows to nothing (an honest empty result), never a 400.
        from src.analytics.queries import SOURCE_TYPE_UNTYPED

        st = source_type.strip().lower()
        if st == SOURCE_TYPE_UNTYPED:
            st_cond = or_(
                Source.source_type.is_(None), func.trim(Source.source_type) == ""
            )
        else:
            st_cond = func.lower(func.trim(Source.source_type)) == st
        st_ids = [sid for (sid,) in session.query(Source.id).filter(st_cond)]
        filters.append(Article.source_id.in_(st_ids) if st_ids else false())

    if source:
        # EVERY source of that name: names are not unique once a source is (domain, feed), and ``.first()`` answered with
        # an arbitrary one of them and silently dropped the others' articles. A typo still 404s.
        # A source whose name is only a Wikidata id is SHOWN by its domain (row 71), so the shown label finds it too.
        # Only those: a domain shared with a properly named feed does not pull that feed's articles in.
        from src.catalog.qid_labels import looks_like_bare_qid as _bare_qid

        named_ids = [
            sid
            for sid, name in session.query(Source.id, Source.name).filter(or_(Source.name == source, Source.domain == source))
            if name == source or _bare_qid(name)
        ]
        if not named_ids:
            raise HTTPException(status_code=404, detail=f"Source '{source}' not found.")
        filters.append(Article.source_id.in_(named_ids))

    if start_date:
        filters.append(Article.published_at >= datetime.fromisoformat(start_date))
    if end_date:
        # A day bound includes that whole day: publication times now carry their time of day (row 66).
        filters.append(published_until(end_date))

    if language:
        filters.append(Article.language == language)

    if tags:
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        if tag_list:
            # .ilike(pattern) binds `pattern` as a parameter; the f-string only
            # builds the literal pattern value, not SQL. (No bindparam name reuse.)
            tag_conditions = [Source.tags.ilike(f"%{t}%") for t in tag_list]
            source_ids = [
                sid for (sid,) in session.query(Source.id).filter(or_(*tag_conditions)).distinct()
            ]
            filters.append(Article.source_id.in_(source_ids) if source_ids else false())

    return filters


# Advanced-search sorting (brief §2.D, "important" — thinner corpus creation): order
# articles by a chosen METADATA field instead of always recency/relevance. These are
# honest orderings of real metadata, never a relevance/quality score.
_SORT_FIELDS = {"date", "source", "title", "language", "top_keyword", "words", "sentiment",
                "relevance"}
# The metadata sorts that read one Article column (``source`` joins, ``relevance`` is the
# FTS order). ``words`` and ``sentiment`` are Q615's table columns: a stored count and a
# stored VADER score, each sorted as the number it is -- never combined into anything.
# A row with no value (no word count yet, a non-English article with no sentiment) sorts
# as the lowest value, in either direction's natural place, rather than being dropped.
_SORT_COLUMNS: dict = {
    "title": Article.title,
    "language": Article.language,
    "date": Article.published_at,
    "top_keyword": Article.top_keyword_count,
    "words": Article.word_count,
    "sentiment": Article.sentiment_score,
}
# "top_keyword" orders by Article.top_keyword_count -- the PRECOMPUTED count of the
# article's OWN most-mentioned keyword (rulings 23/38/39), which is a different
# question from _KEYWORD_COUNT_SORT below: that one counts the keyword you SEARCHED
# for, this one counts whichever keyword this article talks about most. Both are
# real counts; neither is a relevance or quality score.
# "keyword_count" is a separate sort (it needs the resolved-keyword count map, below),
# only meaningful when the query resolves to a stored keyword.
_KEYWORD_COUNT_SORT = "keyword_count"
# Chunk size for the fts_ids IN(...) resolve query in _query_articles (audit finding
# 2026-07-17) -- stay under SQLite's historical ~999 bound-variable ceiling, the same
# repo-wide invariant as src/analytics/queries.py's _IN_CHUNK/GRAPH_ARTICLE_CAP and
# src/api/search_omni.py's inline 900-chunk loop.
_FTS_ID_CHUNK = 900


def _resolve_count_keyword(session, query: str | None) -> tuple[int | None, str | None]:
    """Resolve ``query`` to a single keyword for per-article counts, or (None, None).

    EXACT normalised match only -- so "keyword count" always means exactly the term you
    searched (the keyword-click case). A boolean/phrase query that is not itself a stored
    keyword resolves to nothing, and counts are simply not shown -- never a loose or
    differently-defined number masquerading under the same label.
    """
    if not query:
        return None, None
    from src.analytics.queries import _normalize
    from src.database.models import Keyword

    norm = _normalize(query)
    if not norm:
        return None, None
    kw = session.query(Keyword).filter_by(normalized_term=norm).first()
    if kw is None:
        return None, None
    return kw.id, kw.term


def _keyword_counts(
    session, keyword_id: int | None, article_ids, seg_missed: list | None = None, where: dict | None = None, watch=None
) -> dict:
    """``{article_id: mention count}`` for a resolved keyword over the given articles.

    A keyword_mentions-only lookup over the unique ``(keyword_id, article_id)`` index --
    never the keyword_mentions->articles decrypt join (the codec column-order perf trap).
    Chunked under the SQLite 999-variable cap.

    ``watch`` (docket row 765): the caller's deadline and memory stop for the statements run on segment files; without
    one, the session's enclosing ``statement_deadline`` when there is one (none: nothing is bounded, as on the session).
    """
    if not keyword_id:
        return {}
    ids = [a for a in article_ids if a is not None]
    if not ids:
        return {}
    from src.database.derived_views import KeywordMentionRead

    out: dict = {}
    for i in range(0, len(ids), 900):
        chunk = ids[i : i + 900]
        for aid, cnt in (
            session.query(KeywordMentionRead.article_id, KeywordMentionRead.count).filter(
                KeywordMentionRead.keyword_id == keyword_id,
                KeywordMentionRead.article_id.in_(chunk),
            )
        ):
            out[aid] = cnt
    from src.database import segment_search as _segsearch

    segs = _segsearch.active()
    if segs is not None:  # R826 stage 4c: an article in a segment file has its mentions there
        # A segment that could not be read gives no count (absent, so the row shows none), and is named in ``seg_missed``.
        # ``where`` names the file each id was read from (a search's hits, or the page's rows); without it the id ranges do.
        if watch is None:
            from src.database.maintenance import other_connection_watch

            watch = other_connection_watch(session)
        out.update(_segsearch.keyword_counts(segs, keyword_id, ids, missed=seg_missed, where=where, watch=watch))
    return out


def _segment_where(rows) -> dict:
    """``{id: segment}`` for the rows read from a segment file (R826 stage 4c); a main-file row is absent."""
    return {a.id: seg for a in rows if (seg := getattr(a, "segment", None))}


def _top_keyword_fields(a, top_terms: dict[int, str] | None) -> dict:
    """The three top-keyword fields, emitted together or all null.

    The term is what makes the count checkable, so an unresolvable id (the keyword was
    pruned after this article was indexed) reports NO top keyword rather than a count
    with nothing to attach it to.
    """
    kid = a.top_keyword_id
    term = (top_terms or {}).get(kid) if kid is not None else None
    if term is None:
        return {"top_keyword": None, "top_keyword_count": None, "top_keyword_tied_n": None}
    return {
        "top_keyword": term,
        "top_keyword_count": a.top_keyword_count,
        "top_keyword_tied_n": a.top_keyword_tied_n,
    }


def _top_keyword_terms(session, articles) -> dict[int, str]:
    """``{keyword_id: term}`` for the top keywords of THESE articles only.

    One small indexed lookup over the page's distinct ids -- never a join from articles
    to keywords, which would drag whole article rows (content first in column order)
    back through the SQLCipher codec for one short string. Absent ids simply do not
    appear: a keyword the pruner has since removed leaves the pair unresolvable, and
    :func:`_article_row` reports that as no top keyword rather than as a bare number.
    """
    ids = {a.top_keyword_id for a in articles if a.top_keyword_id is not None}
    if not ids:
        return {}
    from src.analytics.queries import _hidden_predicate
    from src.database.models import Keyword

    # A stored top keyword that the stoplist now hides (R111 step T2) is left out, like a pruned
    # one: the row then reports NO top keyword, because the next-best word is only known after the
    # stored top is recomputed (T3), and naming a count beside a different word would be wrong.
    is_hidden = _hidden_predicate()
    out: dict[int, str] = {}
    id_list = sorted(ids)
    for i in range(0, len(id_list), _FTS_ID_CHUNK):
        chunk = id_list[i : i + _FTS_ID_CHUNK]
        for kid, term, norm in session.query(Keyword.id, Keyword.term, Keyword.normalized_term).filter(
            Keyword.id.in_(chunk)
        ):
            if not is_hidden(norm):
                out[kid] = term
    return out


def _article_row(
    a, *, keyword_count: int | None = None, top_terms: dict[int, str] | None = None
) -> dict:
    """The canonical /api/articles result dict (shared by the FTS, browse + ids paths).

    ``provenance`` is the descriptive content-provenance class (a channel, never a
    score); ``keyword_count`` is the searched keyword's mentions in this article, or
    null when the corpus has no single resolved keyword.
    """
    src = a.source
    return {
        "id": a.id,
        "title": a.title,
        "url": a.url,
        "canonical_url": a.canonical_url,
        "source": _source_label(src.name, src.domain) if src else "Unknown",
        # Descriptive ingestion channel (wikipedia/newsletter/statistics/web) derived
        # from the source -- a filterable label, never a quality/credibility verdict.
        "provenance": provenance_of(src.domain if src else None, src.source_type if src else None),
        # The raw content-provenance CHANNEL asserted on the source (news/newsletter/
        # wiki/statistics/law/market/discovery/...): an ASSERTED descriptive fact known
        # by construction (the ingest path / catalog), never a quality score. Broader
        # than the curated `provenance` class above.
        "source_type": src.source_type if src else None,
        "published_at": a.published_at.isoformat() if a.published_at else None,
        # Row 457 (R847): the feed entry's date when the page gave none of its own, flagged as the feed's on screen.
        **feed_date_fields(a.published_at, a.feed_entry_published_at),
        "language": a.language,
        # SECONDARY/DEDUCED language (§2.6): set only when `language` is absent; the UI
        # shows it as "deduced", never as the authoritative language.
        "detected_language": a.detected_language,
        # Stored sentiment (VADER at ingest/re-index, English-only) -- null for
        # non-English / not-yet-re-indexed articles, never a fabricated neutral.
        "sentiment_score": a.sentiment_score,
        "sentiment_label": a.sentiment_label,
        # Per-article frequency of the searched keyword (null when none resolved).
        "keyword_count": keyword_count,
        # THIS article's own most-mentioned keyword (rulings 23/38/39), precomputed at
        # index time. The three fields are only meaningful TOGETHER, so they are emitted
        # together or not at all: a count with no term is a number a reader cannot check,
        # and the term alone hides how thin the evidence is. `top_keyword_tied_n` > 1 says
        # several keywords share that count and the one named here is simply the
        # lowest-id of them -- an arbitrary pick among equals, which the UI must show as a
        # tie rather than as a winner.
        **_top_keyword_fields(a, top_terms),
        "content": (a.content[:500] + "...")
        if a.content and len(a.content) > 500
        else (a.content or ""),
        "hash": a.hash,
        # Q615's table column: the stored count, null when never measured.
        "word_count": a.word_count,
        # Queue item 61: where the page was fetched from, after its redirects (null when not recorded), and whether that host
        # is another site than the source's domain (null when there is nothing to compare). A feed item's link may redirect
        # to another site (R635), and this row credits the source.
        **fetched_host_fields(a.fetched_host, src.domain if src else None),
        # Q617: a quarantined item reaches a result only when the reader included them,
        # and then it says WHY it was quarantined, on its own row.
        **(
            {"quarantined": True, "quarantine_reason": a.quarantine_reason}
            if a.quarantined else {}
        ),
    }


def _attach_title_translations(db, results: list[dict], ui_lang: str | None) -> list[dict]:
    """S05-08 S2 (Q513 = b): add a ``title_translation`` beside each row that has one.

    ADDITIVE and read-only: ``title`` is never touched, so the original stays what the
    list shows first-hand, and a row with no ``≈`` title simply has no key (never an
    empty string, which would read as "the model translated it to nothing"). Nothing is
    attached unless the reader named a language AND both switches are on -- the
    coordinator's master and the title sweep's own opt-in."""
    if not ui_lang or not results:
        return results
    try:
        from src.ai_layer.translation_sweep import title_translations_for

        found = title_translations_for(db, [r["id"] for r in results], ui_lang)
    except Exception:  # noqa: BLE001 - a missing table on a pre-migration store
        return results
    for r in results:
        tt = found.get(r["id"])
        if tt and (r.get("language") or "").split("-")[0].lower() != ui_lang.split("-")[0].lower():
            r["title_translation"] = tt
    return results


def _python_sort_key(sort_by: str):
    """Key for sorting fetched Article rows (the FTS path) by a metadata field."""
    if sort_by == "top_keyword":
        # A never-indexed article has no top keyword at all. It sorts as 0 rather than
        # being dropped -- the list is a corpus, not a leaderboard, and an article the
        # re-index has not reached yet is missing a MEASUREMENT, not missing keywords.
        # (Sorts by the STORED count: a row whose stored top word is now stoplisted reports no top
        # keyword but still sorts by that count until the T3 recompute, R111.)
        return lambda a: (a.top_keyword_count or 0)
    if sort_by == "title":
        return lambda a: (a.title or "").casefold()
    if sort_by == "language":
        return lambda a: (a.language or "")
    if sort_by == "source":
        return lambda a: (a.source.name if a.source else "").casefold()
    # date: tz-normalise so naive (SQLite) + any aware values stay comparable.
    return lambda a: (a.published_at.replace(tzinfo=None) if a.published_at else datetime.min)


_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fts_id_sort_key(sort_by: str):
    """Sort key over ``(id, value)`` rows for the FTS over-fetch bound (S2.5), on the FETCHED
    column value ``r[1]`` (so content is never decrypted).

    Row 486: the key orders exactly as the browse path's SQL does, so a search and a browse
    sorted by the same column list the same articles in the same order:

    - NULL is its own group, below every value (first ascending, last descending), as SQLite
      orders NULL -- never folded into ``""`` or ``0``;
    - title and source fold ASCII A-Z only, as ``COLLATE NOCASE`` does, and otherwise compare
      by code point (UTF-8 byte order); language compares as stored (binary collation);
    - ties are left to the caller's id-descending pre-sort (row 480).

    Proper Unicode folding in both paths is row 487 (a stored folded key), not this key."""
    if sort_by in ("title", "source"):
        return lambda r: (False, "") if r[1] is None else (True, r[1].translate(_ASCII_FOLD))
    if sort_by == "date":
        return lambda r: (False, datetime.min) if r[1] is None else (True, r[1].replace(tzinfo=None))
    # language, top_keyword, words, sentiment: compared as stored
    return lambda r: (False, 0) if r[1] is None else (True, r[1])


def _load_articles_in_order(session, ids: list[int]) -> list:
    """Load ONLY these article ids as full rows, returned in the given order. Content is
    decrypted for these (<= page-size) rows only — the S2.5 over-fetch bound's phase 3.
    Chunked under SQLite's bound-variable ceiling (``_FTS_ID_CHUNK``) so a caller that asks
    for a thousand rows or more never hits "too many SQL variables".

    Row 506: each row's source comes with the page in ONE more statement (``selectinload``), where
    ``_article_row`` reading ``a.source`` used to issue one statement per distinct source on the page
    (an N+1, measured 3-128 ms for a 50-row page on an encrypted 1M-article file, row 492)."""
    if not ids:
        return []
    from sqlalchemy.orm import selectinload

    by_id: dict = {}
    for i in range(0, len(ids), _FTS_ID_CHUNK):
        chunk = ids[i : i + _FTS_ID_CHUNK]
        by_id.update({
            a.id: a
            for a in session.query(Article).options(selectinload(Article.source)).filter(Article.id.in_(chunk)).all()
        })
    return [by_id[i] for i in ids if i in by_id]


def _not_quarantined_by_index():
    """``articles.id NOT IN (SELECT id FROM articles WHERE quarantined IS 1)``: the browse's
    quarantine exclusion, written so that no ARTICLE ROW is read to apply it.

    The old form, ``quarantined IS NOT 1``, cannot use an index, so the planner read each
    candidate row to test it, and ``quarantined`` sits AFTER ``content`` in the record: reading it
    walks the whole overflow chain of a ~35 KB body, for every row the scan steps over, including
    every row an OFFSET skips. The subquery is answered by the covering ``idx_article_quarantined``
    (usually a handful of ids, built once as a list), after which the outer test is an id lookup.
    The meaning is unchanged: a row is excluded only when its flag is true, so a pre-migration
    NULL (never judged) is kept, exactly as ``.isnot(True)`` kept it.

    Measured on a 40,000-article, 2 GB synthetic store (cold cache, plaintext): the first page
    107 -> 3 ms and a page 20,000 rows deep 715 -> 15 ms (the old form read every skipped row's
    body); the plan went from ``SCAN ... USING INDEX idx_article_published_at`` to ``SCAN ...
    USING COVERING INDEX idx_article_published_at``.

    Cost, measured by the independent read of this change (300,000 rows, tiny bodies, warm,
    plaintext): SQLite builds the id list once PER STATEMENT (twice on a filtered browse: the count
    and the page), so a store where most rows are quarantined pays one pass over those ids for every
    page: about 15 ms at 75,000, 48 ms at 225,000 and 63 ms at 297,000 quarantined ids, against
    about 0.1 ms for the old form's first page on bodies that small. The plan is the same whatever
    the count, so the plan tests cannot see it; the old form was far dearer wherever the bodies are
    real, deep pages are read, the store is cold or encrypted, or the newest rows are quarantined."""
    from sqlalchemy import select

    return Article.id.notin_(select(Article.id).where(Article.quarantined.is_(True)))


def _browse_total_with_source(session) -> tuple[int, str]:
    """``(total, how)``: the UNFILTERED browse total (S3.2: quarantine-EXCLUDED, "unfiltered" meaning no
    OTHER structured filter) -- the corpus-scaled ``COUNT(*) FROM articles WHERE quarantined IS NOT TRUE``
    (P1.3), served from a DATA-AWARE cache keyed on ``PRAGMA data_version`` (the /status pattern) so a
    commit by ANY connection keeps the count EXACT -- and how it was got --
    ``count_cached`` (served from the cache) or ``count_recomputed`` (counted now, because nothing
    was cached for this data version: the first browse since the app started or unlocked, an
    entry that had expired or been evicted, or a write by any connection since the last count; or
    the cache is off, or the probe was unavailable). The browse's per-phase timing names its count
    phase from this, so a recomputed COUNT(*) over the corpus is never filed under the name of the
    cheap case."""
    from src.api.insights import _cached, _data_version

    try:
        bind = session.get_bind()
    except Exception:  # noqa: BLE001 - no bind -> live count
        bind = None
    dv = _data_version(bind) if bind is not None else None
    if dv is None:
        # no probe -> live, never a wrong hit
        return int(session.query(Article).filter(Article.quarantined.isnot(True), *_deletion_pending_gate(session)).count()), "count_recomputed"
    # _cached persists DICT payloads only, so wrap the scalar in a dict (else it is a
    # silent no-op that recomputes COUNT(*) every page — the skeptic finding). The value
    # stays EXACT: data_version invalidates the key on any write.
    cached = _cached(
        f"articles-total|{id(bind)}|{dv}",
        # R856 (4): the same articles the list leaves out. Starting or finishing a delete commits, so the key moves with it.
        lambda: {"count": int(session.query(Article).filter(Article.quarantined.isnot(True), *_deletion_pending_gate(session)).count())},
    )
    # `cached` is True only for a hit; a miss (or a TTL of 0, which returns the bare payload) is a
    # count that was just made.
    return int(cached["count"]), ("count_cached" if cached.get("cached") is True else "count_recomputed")


def _new_search_timer(
    query: str | None, *, browse: bool = False, limit: int | None = None, offset: int = 0
):
    """S5: a per-phase timer for a TEXT search. A BROWSE (no text query) gets one only when the
    caller opts in with ``browse`` -- the article list's own call does, the AI, evidence and
    analysis callers that happen to browse do not -- and its record carries the page size and
    offset. Best-effort — a timing fault must never change what /api/articles returns (the
    instrument_search discipline)."""
    if not query and not browse:
        return None
    try:
        from src.monitoring.search_timing import KIND_BROWSE, SearchPhaseTimer

        if query:
            return SearchPhaseTimer()
        return SearchPhaseTimer(kind=KIND_BROWSE, meta={"limit": limit, "offset": offset})
    except Exception:  # noqa: BLE001 - instrumentation is optional, never blocks a search
        return None


def _record_search_timing(timer) -> None:
    if timer is None:
        return
    try:
        from src.monitoring.search_timing import append_search_timing

        append_search_timing(timer.finish())
    except Exception:  # noqa: BLE001 - best-effort; a record fault never affects the result
        pass


def _query_expander(
    query: str | None,
    *,
    enabled: bool,
    ui_lang: str | None,
    senses: list[str] | None = None,
    cap: int | None = -1,
):
    """Build the R1 cross-language hook for one request, or ``None``.

    ``None`` whenever there is no text query or the reader turned expansion off, and in
    that case every downstream call is byte-identical to before R1 existed -- which is
    what makes ``expand=false`` a real "show me exactly what I typed" and not an
    approximation of one.

    ``ui_lang`` is the reader's own locale. It only ever NARROWS an ambiguous term to the
    ring that matches under that language; it never adds a match, so a reader searching
    outside their UI language is not penalised for it.

    ``senses`` carries the reader's own sense choices as ``term:ring_id`` (R2a). It is the
    answer to the several-senses refusal, so it outranks the narrowing -- but only ever
    among the rings the term already belongs to, and a pin that names anything else is
    reported rather than applied.

    ``cap`` is Q503's fan-out limit. The sentinel ``-1`` means "the ruled default"; ``None``
    means the reader turned the cap OFF, and the two must not be spelled the same way or a
    caller that forgot the argument would silently uncap every search.
    """
    if not query or not enabled:
        return None
    from src.analytics.equivalence import (
        CONCEPT_LITERAL_CAP,
        QueryExpander,
        parse_sense_pins,
    )

    return QueryExpander(
        prefer_language=(ui_lang or "").strip().casefold() or None,
        pinned=parse_sense_pins(senses),
        cap=CONCEPT_LITERAL_CAP if cap == -1 else cap,
    )


def _deletion_pending_gate(session) -> list:
    """R856 (4): the condition that leaves out the articles of a source whose delete has started and not finished, as a
    literal id list (it runs on a segment's connection too, which has no ``derived_meta``; and a subquery would make the
    default browse read every article row for its ``source_id``, where the index answers it now). None at all while no
    delete is open. The ids are read once per data version (``PRAGMA data_version``, the browse total's cache key): starting
    or finishing a delete commits, so the key moves with it, and an unchanged corpus reads nothing. A store whose intent keys
    cannot be read raises: the list is refused rather than shown with the source in it."""
    from src.analytics.quarantine_scope import deleting_sources_select
    from src.api.insights import _cached, _data_version

    def read() -> dict:
        return {"ids": sorted({int(i) for (i,) in session.execute(deleting_sources_select()) if i})}

    try:
        bind = session.get_bind()
    except Exception:  # noqa: BLE001 - no bind: read now
        bind = None
    # Cached only when this read starts its own snapshot AFTER the version was taken: a session already in a read
    # transaction may predate a delete's commit that the probe already counts, and would store a list without it under the
    # new version (security re-read of part 2b). The store's (device, inode) is in the key, so an engine id reused after an
    # unlock or a restore's swap never meets an old entry.
    dv = _data_version(bind) if bind is not None and not session.in_transaction() else None
    store = _store_identity(bind) if dv is not None else None
    if dv is None or store is None:
        ids = read()["ids"]
    else:
        ids = list(_cached(f"deleting-sources|{id(bind)}|{store}|{dv}", read)["ids"])
    return [Article.source_id.not_in(ids)] if ids else []


def _store_identity(bind) -> str | None:
    """``dev:inode`` of the store file ``bind`` opens ("memory" for an in-memory one), or None when it cannot be read."""
    try:
        path = bind.url.database
        if not path or path == ":memory:":
            return "memory"  # one engine's own store, never swapped under it: its id is the identity
        st = os.stat(path)
        return f"{st.st_dev}:{st.st_ino}"
    except Exception:  # noqa: BLE001 - no identity: the caller reads live
        return None  # ``source_id`` is NOT NULL: NOT IN drops no row by its NULL


def _quarantine_gate(include_quarantined: bool) -> list:
    """The conditions that leave quarantined articles out of an article list, an explicit id set or an export (Q617): none of them when the
    reader includes quarantined items, EXCEPT that a stand-in row (a place-holder a repair wrote for a lost article, never data) is left out
    in every case, so a reader that opts in to quarantined items still never sees one."""
    from src.database.stand_in import not_a_stand_in_article

    return [not_a_stand_in_article()] if include_quarantined else [Article.quarantined.isnot(True)]


def _fts_id_query(session, sort_by: str | None):
    """The id-only (+ sort column) query the text path resolves its matched ids with (S2.5's over-fetch bound)."""
    if sort_by == "source":
        return session.query(Article.id, Source.name).outerjoin(Source, Article.source_id == Source.id)
    if sort_by in _SORT_COLUMNS:  # title | language | date | words | sentiment | top_keyword
        return session.query(Article.id, _SORT_COLUMNS[sort_by])
    return session.query(Article.id)  # relevance | keyword_count -> id only


def _query_segmented(
    session, segs, hits, *, id_q_filters, sort_by, descending, keyword_id, limit, offset, timer, coverage,
    plain_gate: bool = True, count_only: bool = False, watch=None, every_id: bool = False,
) -> tuple[list, int]:
    """The text path's resolve, order and page when the matches come from corpus segment files too (R826 stage 4c).

    The same id query (the filters, the quarantine gate and the sort column) runs in the shared file for its ids and in each
    segment for that segment's, as the app's own statements on the segment's connection; the order is then made exactly as
    the path without segments makes it. A segment that cannot answer a step is counted as not searched and its matches are
    left out, never guessed. Page rows come from their own file.

    Row 504 (stage 4f): each file's resolve is ONE statement over ``json_each(:ids)`` (``fts_resolve.resolve_rows``, the
    single-file path's), not one per 900 ids. ``plain_gate`` is that path's: the reader has not asked for quarantined items.

    ``every_id`` (row 1356): the ordered ids of every match and no rows, for the export, which reads them a few at a time.

    ``count_only`` (R864 (2), row 509): the exact count over every file, ``([], total)``, no order and no rows. A segment that
    could not be counted makes no count at all (``CountOverSegments``, or the ``watch``'s own stop), never a lower bound."""
    from src.api.fts_resolve import resolve_rows
    from src.database import segment_search as ss

    q_gate, filters = id_q_filters
    id_q = _fts_id_query(session, sort_by)

    by_seg: dict[int, list[int]] = {}
    shared_ids: list[int] = []
    for i in hits.ids:
        seg = hits.where.get(i)
        if seg is None:
            shared_ids.append(i)
        else:
            by_seg.setdefault(seg, []).append(i)
    id_rows: list = list(resolve_rows(session, id_q, shared_ids, q_gate, filters, sort_by, plain_gate=plain_gate)[0])
    mirror = ss.source_rows(session) if sort_by == "source" else None

    def resolve(seg_no: int, con) -> list:
        if mirror is not None:
            ss.ensure_mirror(con, *mirror)
        with ss.bound(segs, con) as c:
            ss._go_on(segs, con)  # closed before its statement: this segment is not searched
            return resolve_rows(c, id_q, by_seg[seg_no], q_gate, filters, sort_by, plain_gate=plain_gate)[0]

    got, missed = ss.fan_out(segs, resolve, segs=list(by_seg), watch=watch)
    for rows in got.values():
        id_rows.extend(rows)
    if timer is not None:
        timer.phase("resolve")
    if count_only:
        if missed:
            if watch is not None:
                watch.raise_if_stopped()
            raise CountOverSegments("a corpus segment could not be counted")
        _record_search_timing(timer)
        return [], len(id_rows)

    # Row 765: the page's own reads of segment files (the keyword counts it sorts by, its rows) stop when the session's
    # statements would: under the enclosing ``statement_deadline`` when the route has one (none: no watch, as before).
    from src.database.maintenance import other_connection_watch

    page_watch = other_connection_watch(session)
    if sort_by == _KEYWORD_COUNT_SORT and keyword_id:
        surviving = sorted((r[0] for r in id_rows), reverse=True)  # row 480: ties keep browse's order, newest id first
        count_missed: list = []
        cmap = _keyword_counts(  # a segment's from its own mentions
            session, keyword_id, surviving, seg_missed=count_missed, where=hits.where, watch=page_watch,
        )
        if count_missed:  # never sorted as 0: a segment whose counts could not be read is not searched
            missed = sorted(set(missed) | set(count_missed), reverse=True)
            surviving = [i for i in surviving if hits.where.get(i) not in count_missed]
        surviving.sort(key=lambda i: cmap.get(i, 0), reverse=descending)
        ordered_ids = surviving
    elif sort_by == "source" or (sort_by is not None and sort_by in _SORT_COLUMNS):  # rows 471 and 480, as the path above
        by_id_desc = sorted(id_rows, key=lambda r: r[0], reverse=True)
        ordered_ids = [r[0] for r in sorted(by_id_desc, key=_fts_id_sort_key(sort_by), reverse=descending)]
    else:
        keep = {r[0] for r in id_rows}
        ordered_ids = [i for i in hits.ids if i in keep]
        if sort_by in (None, "relevance"):
            # Row 1089 (R1047): the order one file holding the whole library would give, scored again with the library's
            # statistics; each file's own order, and the R1045 sentence, where that cannot be made (a NEAR query, a file
            # not read).
            from src.database import global_rank

            page_end = (offset + limit) if limit is not None else len(ordered_ids)
            ordered_ids, exact = global_rank.reorder(session, segs, hits, ordered_ids, page_end=page_end, watch=page_watch)
            if coverage is not None:
                coverage["relevance_exact"] = bool(exact and not missed)
    if every_id:  # row 1356: the export reads the rows itself, a few at a time
        if missed and coverage is not None:
            newly = [m for m in missed if m not in hits.coverage.not_searched]
            coverage["searched"] = max(0, int(coverage.get("searched", 0)) - len(newly))
        _record_search_timing(timer)
        return ordered_ids, len(ordered_ids)
    # A segment that fails while its page rows load is not searched: its ids leave the ordered list (so the total and the
    # rows shown describe one set) and the page is made again from what is left. At most once per segment.
    while True:
        page_ids = ordered_ids[offset : offset + limit] if limit is not None else ordered_ids
        page_seg: dict[int, list[int]] = {}
        for i in page_ids:
            seg = hits.where.get(i)
            if seg is not None:
                page_seg.setdefault(seg, []).append(i)
        seg_rows, load_missed = ss.load_rows(session, segs, page_seg, watch=page_watch) if page_seg else ({}, [])
        if not load_missed:
            break
        missed = sorted(set(missed) | set(load_missed), reverse=True)
        if coverage is not None:
            coverage["relevance_exact"] = False  # rows left the list: not the one file's order any more
        gone = set(load_missed)
        ordered_ids = [i for i in ordered_ids if hits.where.get(i) not in gone]
    shared_rows = {a.id: a for a in _load_articles_in_order(session, [i for i in page_ids if i not in hits.where])}
    rows = [shared_rows.get(i) or seg_rows.get(i) for i in page_ids]
    result = [r for r in rows if r is not None]
    if missed and coverage is not None:
        newly = [m for m in missed if m not in hits.coverage.not_searched]
        coverage["searched"] = max(0, int(coverage.get("searched", 0)) - len(newly))
    if timer is not None:
        timer.phase("load")
    _record_search_timing(timer)
    return result, len(ordered_ids)


def _parts_top_page(session, segs, query: str, offset: int, limit: int, *, expand, adv, ids_only: bool, coverage, capped,
                    where_out, timer) -> tuple[list, int] | None:
    """Row 1105 A: a capped relevance page over the main file and every part from the search top lists
    (``fts_top_parts.top_page_over_parts``), with what the segment path reports beside it; None (the search runs as before)
    when the lists cannot prove it or a part's rows cannot be read."""
    from src.database import fts_top_parts
    from src.database import segment_search as ss

    got = fts_top_parts.top_page_over_parts(session, segs, query, offset + limit, cap=_MAX_FTS_CANDIDATES, expand=expand,
                                           near_default=adv.near, exact=adv.exact)
    if got is None:
        return None
    ids, where = got
    page_ids = ids[offset : offset + limit]
    if timer is not None:
        timer.phase("fts")
    rows: list = list(page_ids)
    if not ids_only:
        by_seg: dict[int, list[int]] = {}
        for i in page_ids:
            if i in where:
                by_seg.setdefault(where[i], []).append(i)
        seg_rows, missed = ss.load_rows(session, segs, by_seg) if by_seg else ({}, [])
        if missed:
            return None  # a part could not be read: the segment path says which
        shared = {a.id: a for a in _load_articles_in_order(session, [i for i in page_ids if i not in where])}
        rows = [r for r in (shared.get(i) or seg_rows.get(i) for i in page_ids) if r is not None]
        if len(rows) != len(page_ids):
            return None  # a row left between the page and its load: ranked again as before
        if timer is not None:
            timer.phase("load")
    n = len(segs.segments)
    if coverage is not None:
        coverage.update(ss.Coverage(searched=n, total=n, capped=True, cap=_MAX_FTS_CANDIDATES).to_dict())
        coverage["relevance_exact"] = True
    if capped is not None:
        capped["cap"] = _MAX_FTS_CANDIDATES
    if where_out is not None:
        where_out.update({i: where[i] for i in page_ids if i in where})
    _record_search_timing(timer)
    return rows, _MAX_FTS_CANDIDATES


def _query_articles(
    session,
    *,
    query: str | None,
    source: str | None,
    start_date: str | None,
    end_date: str | None,
    language: str | None,
    tags: str | None,
    limit: int | None,
    offset: int,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    provenance: str | None = None,
    source_type: str | None = None,
    keyword_id: int | None = None,
    expand: object | None = None,
    adv: object | None = None,
    time_browse: bool = False,
    coverage: dict | None = None,
    shared_only: bool = False,
    count_cancel: threading.Event | None = None,
    ids_only: bool = False,
    capped: dict | None = None,
    count_all: bool = False,
    where_out: dict | None = None,
    undated_out: dict | None = None,
    ids_out: list | None = None,
) -> tuple[list, int]:
    """Return ``(articles, total)`` applying full-text search + structured filters.

    ``ids_out`` (rows 1140/1141): with ``count_all`` over the main file alone, a list the caller passes in that gets every
    counted id (no order) when they number at most ``_MAX_FTS_CANDIDATES``, so a run over a search can cover every match when
    they fit its bound. Left empty past that, and where the count is made over corpus segment files (the caller then sees
    ``len(ids_out) != total`` and keeps the ranked list).

    ``undated_out`` (row 1055, audit D4-4): a dict the caller passes in. When a publication-date range is set, it gets
    ``{"count": N, "exact": bool}``, N the articles the same query and filters match that carry NO publication date, which
    a date range leaves out; ``count`` is ``None`` (with ``reason``) where it is not counted (corpus segment files are
    searched), and ``exact`` is False when the text search was capped (N then counts among the ranked candidates only).

    ``where_out`` (R826 stage 4f part 3): a dict the caller passes in, filled with ``{id: segment}`` for each returned id
    read from a segment file (an id absent from it was read from the shared file), so a caller aggregating over the
    result reads each article from the file the list read it from.

    ``adv`` is the advanced search's filter set (:class:`~src.api.search_filters.
    AdvancedSearch`, S05-01): its conditions join the structured ones, it can include
    quarantined items (Q617), and it carries the ``exact`` and ``near`` grammar settings
    down to the index. ``None`` is "no advanced filter", byte-identical to before.

    Text search uses SQLite FTS5 (real Boolean AND/OR/NOT, phrases, parenthesised
    precedence) and orders results by relevance; otherwise results are ordered by
    recency. ``sort_by`` (date|source|title|language|top_keyword|keyword_count) overrides that
    order with a metadata ordering (``sort_dir`` asc|desc, default desc). ``provenance`` narrows
    to one content-provenance class; ``source_type`` narrows to one raw source channel.
    ``keyword_id`` enables the ``keyword_count`` sort (the resolved keyword's per-article
    mentions). ``limit=None`` returns every match.

    ``expand`` is the R1 cross-language hook handed to :func:`search_ids` (a
    ``QueryExpander``); ``None`` leaves the matched set byte-identical to before it
    existed. The caller keeps the object so it can publish WHAT was expanded -- the
    search and the sentence describing it then come from one place and cannot disagree.

    ``time_browse`` asks for a BROWSE (no text query) to be timed per phase, count then rows,
    into the search-timing log. Off by default, which leaves every other caller byte-identical.

    ``coverage`` (a dict the caller passes in) is filled when a TEXT search ran over corpus
    segment files (R826 stage 4c): ``searched`` of ``total`` segments, and ``capped``. With no
    segment registered it stays empty and this function runs exactly as before segments.

    ``ids_only`` (row 505) returns ``(ids, total)``: the page's article ids, in the order the
    rows would have come back, without loading the rows. The analysis tabs need only the ids,
    and loading 900 full rows (bodies decrypted) to read their ``id`` was most of an Overview
    call. The ids are the same by construction: every id on the page was read from the
    article table moments earlier in the same read transaction, and the row load only keeps
    the ids it finds. A segmented search still loads its page (a segment that fails while
    its rows load leaves the set, which only a load can tell), then returns the ids, except for
    every match (``limit=None``, the export: it reads the rows itself, and ends if it cannot); a page
    from the search top lists over parts (row 1105 A) returns its ids without a load, since
    every id on it was read from its file's index, and the page's end check (the index's totals
    key) saw no write to that file's index since.

    ``capped`` (a dict the caller passes in) gets ``{"cap": N}`` when a text query matched MORE
    articles than the N candidates full-text search ranks (R864, row 508): the total is then the
    count among those N only, a lower bound, and a sort other than relevance ordered those N only.
    It is asked for one candidate past the cap, so a query matching exactly N is not called capped.

    ``count_all`` (R864 (2), row 509) asks a TEXT query for its exact total instead: every match, unranked and
    uncapped, through the same gate and filters as the list, and no rows (``([], total)``). Over corpus segments it
    counts every file (stage 4f) and raises ``CountOverSegments`` when one cannot be counted; a query of field filters
    alone is a browse, which counts every file the same way.
    """
    from sqlalchemy import and_

    filters = _structured_filters(
        session,
        source=source,
        start_date=start_date,
        end_date=end_date,
        language=language,
        tags=tags,
        provenance=provenance,
        source_type=source_type,
    )
    from src.api.search_filters import AdvancedSearch
    from src.database.fts import field_only_where

    adv = adv if isinstance(adv, AdvancedSearch) else AdvancedSearch()
    filters.extend(adv.conditions(session))
    # Row 1055: the same conditions with the publication range swapped for "no publication date", to count what it leaves out.
    _undated: list | None = None
    if undated_out is not None and (start_date or end_date or adv.published_from or adv.published_to):
        import dataclasses as _dc

        _undated = _structured_filters(
            session, source=source, start_date=None, end_date=None, language=language, tags=tags,
            provenance=provenance, source_type=source_type,
        )
        _undated.extend(_dc.replace(adv, published_from=None, published_to=None).conditions(session))
        _undated.append(Article.published_at.is_(None))
    # R856 (4): a source whose delete is open is out of every list and search, whatever the reader includes. A gate beside
    # the quarantine one rather than a structured filter, so an unfiltered browse keeps its cached total (which leaves the same
    # articles out, ``_browse_total_with_source``). Read after the timer starts (below): nothing is looked up before the clock.
    # Q617: quarantined items are EXCLUDED unless the reader includes them, advanced-only.
    _q_gate = _quarantine_gate(adv.include_quarantined)
    descending = (sort_dir or "desc").lower() != "asc"

    _fo_names_sources = False
    # A query of field filters only (``author:smith``) has nothing to rank: it is a
    # BROWSE with one more condition, so it takes the uncapped browse path below rather
    # than search_ids' bounded candidate list (the displayed total must never be a cap).
    if query:
        refuse_query_limits(query)  # row 1198: too long or nested too deep, refused (422) before any work
        try:
            _fo = field_only_where(query, near_default=adv.near, exact=adv.exact)
        except SearchQueryError as exc:
            # Row 1121: an exclusion no search can run, and row 1198: a query too long or nested too deep, are named
            # refusals whose sentences are translation keys; any other parse error keeps its old 400.
            raise search_query_http_error(exc) from exc
        if _fo is not None:
            from sqlalchemy import text as _sql_text

            filters.append(_sql_text(_fo[0]).bindparams(**_fo[1]))
            if _undated is not None:
                _undated.append(_sql_text(_fo[0]).bindparams(**_fo[1]))
            # A field-only query is a browse with one more condition; over segment files (stage 4f) one that names the
            # sources table reads it through each segment's mirror.
            _fo_names_sources = "sources" in _fo[0]
            query = None
        else:
            refuse_exclusions_only(query)

    fts_ids: list | None = None
    _fts_truncated = False  # row 1055: the ranked list was cut at _MAX_FTS_CANDIDATES (the undated count is then a lower bound)
    # S5: per-phase search timing (best-effort, near-zero); a browse only when asked for
    _timer = _new_search_timer(query, browse=time_browse, limit=limit, offset=offset)
    _dgate = _deletion_pending_gate(session)
    # R826 stage 4c: the segment set when a segment file is registered, else None (and every line below runs as before).
    from src.database import segment_search as _segsearch

    # ``shared_only``: the caller reads the main file alone and says so (the analysis tabs until stage 4f).
    _segs = _segsearch.active() if query and not shared_only else None
    _hits = None
    # Row 509 over segments (stage 4f): the count's deadline and memory stop, for the statements it runs on segment files.
    _watch = None
    if _segs is not None and count_all:
        from src.database.maintenance import other_connection_watch

        _watch = other_connection_watch(session, cancel=count_cancel)
    if query:
        try:
            if _segs is not None and count_all:
                # Every match of every file, unranked and uncapped (R864 (2), row 509), through the same gates as the list.
                _hits = _segsearch.search_everywhere(
                    session, _segs, query, expand=expand, near_default=adv.near, exact=adv.exact,
                    exclude_quarantined=not adv.include_quarantined, exclude_stand_ins=adv.include_quarantined,
                    unranked=True, watch=_watch,
                )
                if _hits is not None and not _hits.coverage.complete():
                    if _watch is not None:
                        _watch.raise_if_stopped()
                    # A segment that could not be read (or a query with no positive term, which no segment answers):
                    # the count is not made, never a lower bound called exact.
                    raise CountOverSegments("a corpus segment could not be counted")
                fts_ids = None if _hits is None else _hits.ids
            elif _segs is not None:
                # Row 1105 A (R1069): the page from the lists in the main file and in every part, when they prove it is the
                # one-file ranking's page (row 1089), for the same capped relevance list as the single-file path below.
                if (sort_by in (None, "relevance") and not filters and not _dgate and not adv.include_quarantined
                        and limit is not None and offset is not None):
                    _over = _parts_top_page(session, _segs, query, int(offset), int(limit), expand=expand, adv=adv,
                                            ids_only=ids_only, coverage=coverage, capped=capped, where_out=where_out,
                                            timer=_timer)
                    if _over is not None:
                        return _over
                _hits = _segsearch.search_everywhere(
                    session, _segs, query, expand=expand, near_default=adv.near, exact=adv.exact,
                    exclude_quarantined=not adv.include_quarantined,  # R875, row 541: as the single-file path below
                    exclude_stand_ins=adv.include_quarantined,  # row 547
                )
                fts_ids = None if _hits is None else _hits.ids
            elif count_all:
                # Every match, in no order: nothing is ranked or listed, only counted (row 509).
                fts_ids = search_ids(
                    session, query, -1, expand=expand,  # type: ignore[arg-type]
                    near_default=adv.near, exact=adv.exact, ranked=False,
                )
            else:
                # Row 1093 (R1057): the page from the per-word top lists when it can be proved to be the full ranking's page,
                # for a capped relevance list with nothing else to filter; None ranks every match below, as before.
                if (sort_by in (None, "relevance") and not filters and not _dgate and not adv.include_quarantined
                        and limit is not None and offset is not None):  # keyword_id serves only the keyword-count sort
                    from src.database import fts_top as _fts_top

                    _top = _fts_top.top_page(session, query, int(offset) + int(limit), cap=_MAX_FTS_CANDIDATES,
                                             expand=expand, near_default=adv.near, exact=adv.exact)
                    if _top is not None:
                        if capped is not None:
                            capped["cap"] = _MAX_FTS_CANDIDATES
                        page_ids = _top[int(offset) : int(offset) + int(limit)]
                        if _timer is not None:
                            _timer.phase("fts")
                        result = (list(page_ids) if ids_only else _load_articles_in_order(session, page_ids)), _MAX_FTS_CANDIDATES
                        if _timer is not None:
                            _timer.phase("load")
                        _record_search_timing(_timer)
                        return result
                # One past the cap (R864): whether more articles match than are ranked is then known, at no
                # extra query. The extra id is dropped, so the list and its order are the cap's as before.
                # R875, row 541: the cap counts the articles this list can show. A quarantined match the reader has
                # not asked for is left out in the ranking query itself, so it never fills a ranked place, and "At
                # least N" is never said because of articles the list then hides.
                fts_ids = search_ids(
                    session, query, _MAX_FTS_CANDIDATES + 1, expand=expand,  # type: ignore[arg-type]
                    near_default=adv.near, exact=adv.exact, exclude_quarantined=not adv.include_quarantined,
                    exclude_stand_ins=adv.include_quarantined,  # row 547: the list never shows one, so it ranks none
                )
                if fts_ids is not None and len(fts_ids) > _MAX_FTS_CANDIDATES:
                    fts_ids = fts_ids[:_MAX_FTS_CANDIDATES]
                    _fts_truncated = True
                    if capped is not None:
                        capped["cap"] = _MAX_FTS_CANDIDATES
        except SearchQueryError as exc:
            raise search_query_http_error(exc) from exc
        if _timer is not None:
            _timer.phase("fts")

    if _hits is not None and coverage is not None:
        coverage.update(_hits.coverage.to_dict())
    if _hits is not None and _hits.coverage.capped and capped is not None:
        # R864 (4): the segment search's own cap (it calls the merged list capped when it reaches it) -- a lower bound too.
        capped["cap"] = int(_hits.coverage.cap or _MAX_FTS_CANDIDATES)
    if fts_ids is not None:
        # A text query was given. fts_ids is relevance-ordered (best first).
        if not fts_ids:
            if _undated is not None:
                undated_out.update(count=0, exact=True)  # type: ignore[union-attr]
            _record_search_timing(_timer)
            return [], 0
        if _hits is not None and (_hits.where or (sort_by in (None, "relevance") and not count_all and _hits.match)):
            if _undated is not None:
                undated_out.update(count=None, exact=False, reason="segments")  # type: ignore[union-attr]
            # The segments get the gate as the same literal list (they have no ``derived_meta``). A relevance list whose
            # matches all sit in the main file comes here too: the library's statistics still order it (row 1089).
            seg_rows, seg_total = _query_segmented(
                session, _segs, _hits, id_q_filters=(_q_gate, [*filters, *_dgate]), sort_by=None if count_all else sort_by,
                descending=descending, keyword_id=keyword_id, limit=limit, offset=offset, timer=_timer, coverage=coverage,
                plain_gate=not adv.include_quarantined, count_only=count_all, watch=_watch,
                every_id=ids_only and limit is None,
            )
            if ids_only and limit is None:
                if where_out is not None:
                    where_out.update({i: _hits.where[i] for i in seg_rows if i in _hits.where})
                return seg_rows, seg_total
            if where_out is not None:
                where_out.update({a.id: _hits.where[a.id] for a in seg_rows if a.id in _hits.where})
            return ([a.id for a in seg_rows] if ids_only else seg_rows), seg_total
        # OVER-FETCH BOUND (S2.5): resolve the surviving ids (fts ∩ filters) in the FINAL
        # order via an id-only (+ sort-column) query — NEVER load the whole matched set of
        # FULL Article rows. The old code did `session.query(Article)...all()`, dragging
        # every match's ~35 KB `content` through the SQLCipher codec (the measured 25 s at a
        # broad match on the field corpus) only to sort + paginate. Now content is decrypted
        # for the PAGE only (<= limit rows) — the whole-match work is an index/id-column scan.
        if count_all:
            sort_by = None  # an id-only resolve: the count needs no sort value
        id_q = _fts_id_query(session, sort_by)
        # Row 504: ONE statement over json_each(:ids) (fts_ids can carry search_ids's 20,000 candidates, past
        # SQLite's bound-variable ceiling, which once meant a statement per 900 ids), answered from the sort
        # column's index when the matches are many for the size of the store. The quarantine gate is always on
        # (S3.2: an FTS match on a quarantined article's text never surfaces it; a never-judged NULL is kept).
        from src.api.fts_resolve import resolve_rows

        # R856 (4): the deletion gate rides with the filters, never the gate list: the index form reads no condition of
        # q_gate, and any filter sends the resolve to the row form, which applies it. With no delete open it is empty.
        id_rows, _resolve_form = resolve_rows(
            session, id_q, fts_ids, _q_gate, [*filters, *_dgate], sort_by, plain_gate=not adv.include_quarantined
        )
        if _timer is not None:
            _timer.phase("resolve")
        if _undated is not None:
            # The ranked candidates again, through the same gates, with "no publication date" in place of the range.
            u_rows, _u_form = resolve_rows(
                session, _fts_id_query(session, None), fts_ids, _q_gate, [*_undated, *_dgate], None,
                plain_gate=not adv.include_quarantined,
            )
            # Capped (the list ranks _MAX_FTS_CANDIDATES only): the count is among those, a lower bound. Never capped when counting.
            undated_out.update(count=len(u_rows), exact=count_all or not _fts_truncated)  # type: ignore[union-attr]
        if count_all:
            if ids_out is not None and len(id_rows) <= _MAX_FTS_CANDIDATES:
                ids_out.extend(int(r[0]) for r in id_rows)
            _record_search_timing(_timer)
            return [], len(id_rows)

        if sort_by == _KEYWORD_COUNT_SORT and keyword_id:
            # Order by the searched keyword's per-article frequency (mentions-only lookup).
            # Row 480: ties keep browse's order (newest id first) -- the stable sort below
            # preserves this pre-order in both directions, so a tie is never left in the
            # order the chunked id query happened to return.
            surviving = sorted((r[0] for r in id_rows), reverse=True)
            cmap = _keyword_counts(session, keyword_id, surviving, where={})  # every id here is the main file's
            surviving.sort(key=lambda i: cmap.get(i, 0), reverse=descending)
            ordered_ids = surviving
        elif sort_by == "source" or (sort_by is not None and sort_by in _SORT_COLUMNS):
            # Row 471: "source" is not in _SORT_COLUMNS (it needs the Source join above), and
            # this branch once read only that dict, so a text search sorted by source came
            # back in relevance order while browse sorted it.
            # Row 480: pre-sorted newest id first, as browse breaks ties (Article.id.desc());
            # Python's sort is stable with reverse=True too, so ties keep that order.
            by_id_desc = sorted(id_rows, key=lambda r: r[0], reverse=True)
            ordered_ids = [
                r[0]
                for r in sorted(by_id_desc, key=_fts_id_sort_key(sort_by), reverse=descending)
            ]
        else:  # default: relevance order, existing+filtered ids only (fts_ids order)
            keep = {r[0] for r in id_rows}
            ordered_ids = [i for i in fts_ids if i in keep]
        total = len(ordered_ids)
        page_ids = ordered_ids[offset : offset + limit] if limit is not None else ordered_ids
        result = (list(page_ids) if ids_only else _load_articles_in_order(session, page_ids)), total
        if _timer is not None:
            _timer.phase("load")
        _record_search_timing(_timer)
        return result

    # No text query: browse by the chosen metadata order (default recency).
    # S3.2: quarantined articles are EXCLUDED BY DEFAULT -- ALWAYS applied, never
    # gated on `if filters:` (so the common no-filter browse still excludes them),
    # and `_browse_total_with_source` is itself quarantine-aware so the S2.3 cached-total
    # optimisation is preserved rather than forced onto the live-count path below.
    #
    # A PAGED browse asks for ids first (``Article.id`` alone, ordered and cut by the database) and
    # loads full rows for the page only, exactly as the text path has since S2.5. Selecting
    # ``Article`` here carried every row's ``content`` into the sorter of any ordering an index
    # does not give (a language filter, a title sort: all matching rows' bodies sorted, and spilled
    # to temp files when they did not fit) and read the whole body of every row an OFFSET skipped.
    # ``limit=None`` with ``ids_only`` (the export, row 1356) selects ids the same way, all of them;
    # ``limit=None`` alone keeps the single full-row query.
    paged = limit is not None or ids_only
    if paged:
        # The quarantine gate with the exclusion answered by the index: a stand-in row is quarantined, so the
        # default view leaves it out through the same list, and a reader that opts in to quarantined items
        # still gets the stand-in condition (``_quarantine_gate``'s second form).
        q = session.query(Article.id).filter(
            *(_quarantine_gate(True) if adv.include_quarantined else [_not_quarantined_by_index()]), *_dgate
        )
    else:
        q = session.query(Article).filter(*_q_gate, *_dgate)
    count_phase = "count_live"
    if filters or adv.include_quarantined:
        if filters:
            q = q.filter(and_(*filters))
        total = q.count()  # filtered: bounded by the filter, computed live
    else:
        # S2.3: data-aware cached corpus COUNT(*); the phase says whether it was served or made
        total, count_phase = _browse_total_with_source(session)
    if _timer is not None:
        _timer.phase(count_phase)
    if _undated is not None:
        if _segsearch.active() is not None and not shared_only:
            undated_out.update(count=None, exact=False, reason="segments")  # type: ignore[union-attr]
        else:
            undated_out.update(  # type: ignore[union-attr]
                count=session.query(Article.id).filter(
                    *(_quarantine_gate(True) if adv.include_quarantined else [_not_quarantined_by_index()]), *_dgate,
                    and_(*_undated),
                ).count(),
                exact=True,
            )
    # Stage 4f: a browse reads every corpus segment file too. A paged browse merges each file's first ``offset + limit``
    # rows in the browse's own order; the export (``limit=None``, every row) still reads the main file alone and says so.
    _bsegs = None if shared_only else _segsearch.active()
    if _bsegs is not None and limit is not None:  # paged
        return _browse_segmented(
            session, _bsegs, gate=[*(_quarantine_gate(True) if adv.include_quarantined else [_not_quarantined_by_index()]), *_dgate],
            filters=filters, sort_by=sort_by, descending=descending, limit=limit, offset=offset, ids_only=ids_only,
            main_total=total, timer=_timer, coverage=coverage, mirror_needed=_fo_names_sources, count_all=count_all,
            count_cancel=count_cancel, where_out=where_out,
        )
    if _bsegs is not None and coverage is not None:
        coverage.update(
            _segsearch.Coverage(searched=0, total=len(_bsegs.segments), cap=0, not_covered=len(_bsegs.segments)).to_dict()
        )
    # Annotated because the branches are genuinely different SQLAlchemy types (a
    # CollationClause for the two text columns, a mapped attribute for the rest) and
    # inference takes whichever branch it reads first, then rejects every other one.
    # They share a base, but SQLAlchemy's generics are invariant, so no common
    # PARAMETERISED type accepts both -- ColumnOperators works precisely because it is
    # the un-parameterised operator base, and only .desc()/.asc() are called here.
    order_col: ColumnOperators
    if sort_by == "source":
        # COLLATE NOCASE so alphabetical order is case-insensitive AND matches the
        # FTS path's Python casefold (otherwise SQLite's binary collation sorts all
        # capitals before lowercase — "Zeta" before "apple").
        q = q.outerjoin(Source, Article.source_id == Source.id)
        order_col = Source.name.collate("NOCASE")
    elif sort_by == "title":
        order_col = Article.title.collate("NOCASE")
    elif sort_by == "language":
        order_col = Article.language
    elif sort_by == "top_keyword":
        order_col = Article.top_keyword_count
    elif sort_by == "words":
        order_col = Article.word_count
    elif sort_by == "sentiment":
        order_col = Article.sentiment_score
    else:  # date / relevance without a query / default
        order_col = Article.published_at
    q = q.order_by(order_col.desc() if descending else order_col.asc(), Article.id.desc())
    if limit is not None:
        q = q.offset(offset).limit(limit)
    if ids_only:
        # Row 505: the ordered page ids, not their rows. Row 1356: read a few thousand at a time into eight bytes each, for every match can be millions.
        rows: Sequence = array("q", (r[0] for r in q.yield_per(5000))) if limit is None else [r[0] for r in q.all()]
    elif paged:
        rows = _load_articles_in_order(session, [r[0] for r in q.all()])
    else:
        rows = q.all()
    if _timer is not None:
        _timer.phase("rows")
    _record_search_timing(_timer)
    return rows, total  # type: ignore[return-value]  # an array when every id is asked for


def _browse_segmented(
    session, segs, *, gate: list, filters: list, sort_by, descending: bool, limit: int, offset: int, ids_only: bool,
    main_total: int, timer, coverage, mirror_needed: bool, count_all: bool = False, count_cancel=None,
    where_out: dict | None = None,
) -> tuple[list, int]:
    """A paged browse over the main file and every corpus segment file (R826 stage 4f).

    Each file answers its count and its first ``offset + limit`` rows in the browse's order (the same gate, filters and
    order statement, run on the segment's connection as the app's own statements). The union of every file's first rows
    holds the first rows of all of them, so the merge, made with the text path's sort key (rows 480 and 486: the order
    SQLite gives a browse, ties newest id first), is the page a single file would give. ``main_total`` is the main file's
    count as the browse made it (cached when unfiltered).

    An id both files hold is the segment's, as the text search counts it: the main copy leaves the page and the total. A
    segment that cannot answer, or whose page rows cannot be read, is not searched: its rows and its count leave, and the
    coverage says so (row 557), never guessed. For the exact count (``count_all``, a field-only query's) a segment not
    searched makes no count at all (``CountOverSegments``), never a lower bound called exact."""
    from sqlalchemy import and_, func

    from src.database import segment_search as ss

    key = sort_by if (sort_by == "source" or sort_by in _SORT_COLUMNS) else "date"
    if key == "source":
        sel = session.query(Article.id, Source.name).outerjoin(Source, Article.source_id == Source.id)
        order_col: ColumnOperators = Source.name.collate("NOCASE")
    else:
        col = _SORT_COLUMNS[key]
        sel = session.query(Article.id, col)
        order_col = col.collate("NOCASE") if key == "title" else col

    def gated(q):
        q = q.filter(*gate)
        return q.filter(and_(*filters)) if filters else q

    want = offset + limit
    top = gated(sel).order_by(order_col.desc() if descending else order_col.asc(), Article.id.desc())
    count_stmt = gated(session.query(func.count(Article.id))).statement
    # Main-file rows inside a segment's id range: none in a corpus the registry kept apart, so this is a primary-key range
    # read that finds nothing. Any it finds may be the segment's own rows again, which the segment then answers for.
    inside: dict[int, list[int]] = {}
    for s in segs.segments:
        cond = Article.id.between(s.id_lo, s.id_hi) if s.id_hi is not None else Article.id >= s.id_lo
        found = [int(r[0]) for r in gated(session.query(Article.id)).filter(cond)]
        if found:
            inside[s.seg_no] = found
    main_rows = [tuple(r) for r in top.limit(want + sum(len(v) for v in inside.values())).all()]
    mirror = ss.source_rows(session) if (key == "source" or mirror_needed) else None

    def run(seg_no: int, con) -> tuple[int, list, set]:
        if mirror is not None:
            ss.ensure_mirror(con, *mirror)
        with ss.bound(segs, con) as c:
            ss._go_on(segs, con)
            n = int(c.execute(count_stmt).scalar() or 0)
            ss._go_on(segs, con)
            rows = [tuple(r) for r in c.execute(top.limit(want).statement)]
            both: set = set()
            mine = inside.get(seg_no) or []
            for j in range(0, len(mine), _FTS_ID_CHUNK):
                ss._go_on(segs, con)
                part = mine[j : j + _FTS_ID_CHUNK]
                both.update(int(r[0]) for r in c.execute(gated(session.query(Article.id)).filter(Article.id.in_(part)).statement))
        return n, rows, both

    from src.database.maintenance import other_connection_watch

    watch = None
    if count_all:  # the exact count's deadline, memory stop and supersede reach the segments' statements (part 1)
        watch = other_connection_watch(session, cancel=count_cancel)
    got, missed = ss.fan_out(segs, run, watch=watch)
    if timer is not None:
        timer.phase("segments")
    if count_all:  # the count only: no page is made
        if missed:
            if watch is not None:
                watch.raise_if_stopped()
            raise CountOverSegments("a corpus segment could not be counted")
        dup_all = set().union(*(b for _n, _r, b in got.values())) if got else set()
        _record_search_timing(timer)
        return [], main_total - len(dup_all) + sum(n for n, _r, _b in got.values())
    key_fn = _fts_id_sort_key(key)
    # Row 765: the page's row load from segment files stops when the session's statements would (the enclosing
    # ``statement_deadline`` when the route has one; none: no watch, as before). ``watch`` above is the count's only.
    page_watch = other_connection_watch(session)
    while True:
        dup = set().union(*(b for _n, _r, b in got.values())) if got else set()
        total = main_total - len(dup) + sum(n for n, _r, _b in got.values())
        where: dict[int, int] = {}
        rows = [r for r in main_rows if r[0] not in dup]
        for seg_no, (_n, srows, _b) in got.items():
            for r in srows:
                where[int(r[0])] = seg_no
            rows.extend(srows)
        rows.sort(key=lambda r: r[0], reverse=True)
        rows.sort(key=key_fn, reverse=descending)
        page_ids = [int(r[0]) for r in rows[offset : offset + limit]]
        page_seg: dict[int, list[int]] = {}
        for i in page_ids:
            if i in where:
                page_seg.setdefault(where[i], []).append(i)
        seg_rows, load_missed = ss.load_rows(session, segs, page_seg, watch=page_watch) if page_seg else ({}, [])
        if not load_missed:
            break
        for m in load_missed:  # its rows leave the page and its count the total; at most once per segment
            got.pop(m, None)
        missed = sorted(set(missed) | set(load_missed), reverse=True)
    if coverage is not None:
        n_segs = len(segs.segments)
        coverage.update(ss.Coverage(searched=n_segs - len(missed), total=n_segs, cap=0, not_searched=missed).to_dict())
    if where_out is not None:
        where_out.update({i: where[i] for i in page_ids if i in where})
    if ids_only:
        result: list = page_ids
    else:
        shared_rows = {a.id: a for a in _load_articles_in_order(session, [i for i in page_ids if i not in where])}
        result = [r for r in (shared_rows.get(i) or seg_rows.get(i) for i in page_ids) if r is not None]
    if timer is not None:
        timer.phase("rows")
    _record_search_timing(timer)
    return result, total


def _coverage_complete(coverage: dict) -> bool:
    """Row 557: whether a search read every corpus file (no segment files, or every one searched)."""
    if not coverage:
        return True
    return int(coverage.get("searched", 0)) >= int(coverage.get("total", 0))


def _across_parts(coverage: dict | None) -> bool:
    """R1044 (row 1083): the ranked matches were merged from the shared file and at least one segment file, and (row 1089,
    R1047) not ordered with the whole library's statistics, which give the one-file order exactly."""
    return bool(coverage) and int((coverage or {}).get("searched") or 0) >= 1 and not (coverage or {}).get("relevance_exact")


def _parts_capped(coverage: dict | None) -> bool:
    """Row 1123: a search over the shared file and at least one segment file passed the candidate cap, and its rows were not
    proved to be the one-file rows: each file kept its own best matches before the merge, so the set kept can differ from
    one file's. ``relevance_exact`` on a capped list is that proof (row 1089's ``reorder`` gives it only when no row past the
    cap can reach the rows asked for, the whole list for an export), so it says nothing then, as before."""
    c = coverage or {}
    return int(c.get("searched") or 0) >= 1 and bool(c.get("capped")) and not c.get("relevance_exact")


def _segments_unread(coverage: dict) -> int:
    """Row 557: the segment files a search could not read: not searched, less those this kind of search does not reach yet
    (``not_covered``, which the page names with its own reason). 0 when there are none."""
    if not coverage:
        return 0
    total, searched = int(coverage.get("total", 0)), int(coverage.get("searched", 0))
    return max(0, total - searched - int(coverage.get("not_covered", 0)))


# API Endpoints
@app.get("/api/articles", response_model=dict)
@limiter.limit("100/hour")
def search_articles(  # plain def -> Starlette threadpool (S2.5): the synchronous DB +
    # SQLCipher-codec work must NOT run on the event loop, where it froze the single
    # worker for the whole query (the documented unlock/restore/task-manager freeze family).
    request: Request,
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    ids: str | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    provenance: str | None = None,
    source_type: str | None = None,
    limit: int = 100,
    offset: int = 0,
    expand: bool = True,
    ui_lang: str | None = None,
    sense: list[str] | None = Query(None),
    literal_cap: bool = Query(
        True,
        description="Q503: cap the cross-language fan-out at 40 forms, most frequent "
        "first. false = search every form the concept has.",
    ),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
):
    """
    Search and filter articles with advanced options.

    Parameters:
    - query: Boolean full-text search over title+content. Supports AND/OR/NOT,
      "quoted phrases", and parentheses with correct precedence (SQLite FTS5).
    - source: Filter by source name.
    - start_date: Filter by start date (YYYY-MM-DD).
    - end_date: Filter by end date (YYYY-MM-DD).
    - language: Filter by language code (e.g., "en", "fr").
    - tags: Filter by source tags (comma-separated).
    - provenance: Narrow to one content-provenance class (wikipedia|web|newsletter|
      statistics) -- a descriptive ingestion-channel filter, never a quality score.
    - source_type: Narrow to one raw source channel (news|newsletter|wiki|statistics|
      law|market|discovery|...) -- an asserted descriptive fact, never a quality score.
      Not a fixed enum; an unknown value returns no results (never a 400).
    - sort_by: Order by a metadata field (date|source|title|language), by top_keyword
      (how often THIS article's own most-mentioned keyword appears in it -- precomputed
      at index time), or by keyword_count (the SEARCHED keyword's per-article mentions,
      when the query is a stored keyword). The last two answer different questions and
      are never mixed. Default: relevance for a text query, else recency. Never a score.
    - sort_dir: asc|desc (default desc).
    - limit: Maximum number of results to return (default: 100).
    - offset: Offset for pagination (default: 0).
    - expand: cross-language concept expansion (R1), on by default; false narrows the
      search to exactly the words typed.
    - ui_lang: the reader's locale. It only ever NARROWS an ambiguous term, never adds.
    - sense: repeatable ``term:ring_id``, the reader's own answer to the several-senses
      refusal (R2a). It selects among the rings that term already belongs to and nothing
      else; a pin naming any other ring is reported in ``cross_language``, not applied.

    Each result carries ``provenance`` (its content-provenance class) and
    ``keyword_count`` (mentions of the searched keyword, or null); the response carries
    ``keyword_for_count`` -- the resolved keyword whose counts are shown, or null.

    The advanced filter set (S05-01, :func:`~src.api.search_filters.advanced_search_params`)
    adds languages over asserted and detected, sources, countries, regions, the collected
    range, word counts, sentiment, mentioned dates, include-quarantined and the exact /
    NEAR settings. The response's ``ordering`` states what order the list is in, because
    a relevance-ranked list is not a sample of anything (LESSONS.md, 2026-09-05).
    """
    logger.info(f"Search request: {query_shape(query)}, limit={limit}, offset={offset}")  # row 1237: never the query

    # Treat "all"/"" as no provenance filter; otherwise it must be a known class.
    provenance = (provenance or "").strip().lower() or None
    if provenance == "all":
        provenance = None

    # The raw source_type channel facet (news/newsletter/wiki/statistics/law/market/
    # discovery/...): descriptive, not a fixed enum, so no 400 -- "all"/"" = no filter,
    # an unknown value narrows to an honest empty result.
    source_type = (source_type or "").strip().lower() or None
    if source_type == "all":
        source_type = None

    if limit < 1 or limit > 1000:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 1000")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset must be non-negative")
    if sort_by is not None and sort_by not in _SORT_FIELDS and sort_by != _KEYWORD_COUNT_SORT:
        raise HTTPException(
            status_code=400,
            detail=f"sort_by must be one of {sorted(_SORT_FIELDS | {_KEYWORD_COUNT_SORT})}",
        )
    if sort_dir is not None and sort_dir.lower() not in ("asc", "desc"):
        raise HTTPException(status_code=400, detail="sort_dir must be asc or desc")
    if provenance is not None and provenance not in PROVENANCE_CLASSES:
        raise HTTPException(
            status_code=400, detail=f"provenance must be one of {sorted(PROVENANCE_CLASSES)}"
        )
    _validate_date(start_date, "start_date")
    _validate_date(end_date, "end_date")

    # Resolve the searched term to a single keyword for per-article counts (exact match
    # only -> "keyword count" always means exactly that keyword, or is simply absent).
    kw_id, kw_term = _resolve_count_keyword(db, query)

    # Explicit id set (e.g. a card-seeded analysis corpus): fetch exactly those
    # articles, preserving the requested order. Bypasses FTS; bounded to 1000.
    if ids:
        id_list = [int(x) for x in ids.split(",") if x.strip().lstrip("-").isdigit()][:1000]
        # S3.2: quarantined articles are EXCLUDED BY DEFAULT here too -- an explicit
        # id set (e.g. a card-seeded analysis corpus) must not resurface one.
        by_id = {
            a.id: a
            for a in (
                db.query(Article)
                .filter(Article.id.in_(id_list), *_quarantine_gate(adv.include_quarantined), *_deletion_pending_gate(db))
                .all()
                if id_list
                else []
            )
        }
        ordered = [by_id[i] for i in id_list if i in by_id]
        # A provenance filter still applies to a fixed id set (bounded <=1000): derive
        # each article's class from its source -- no extra query, the rows are loaded.
        if provenance:
            ordered = [
                a
                for a in ordered
                if provenance_of(a.source.domain if a.source else None,
                                 a.source.source_type if a.source else None) == provenance
            ]
        if source_type:
            from src.analytics.queries import SOURCE_TYPE_UNTYPED

            ordered = [
                a
                for a in ordered
                if ((a.source.source_type or "").strip().lower() or SOURCE_TYPE_UNTYPED)
                == source_type
            ]
        cmap = _keyword_counts(db, kw_id, [a.id for a in ordered], where=_segment_where(ordered))
        tmap = _top_keyword_terms(db, ordered)
        results = [
            _article_row(a, keyword_count=cmap.get(a.id), top_terms=tmap) for a in ordered
        ]
        _attach_title_translations(db, results, ui_lang)
        return {
            "total": len(ordered),
            "limit": limit,
            "offset": 0,
            "results": results,
            "keyword_for_count": kw_term,
            "ordering": result_ordering(None, sort_by, sort_dir, ids=True),
        }

    # R1 (2026-09-05): cross-language expansion, ON by default per the ruling and
    # DISCLOSED in the payload below. `expand=false` is the "narrow to the literal term"
    # click -- the same request with the hook off, so the two readings are one parameter
    # apart and the reader can always get back to exactly what they typed.
    # Q610: the "exact" reading is what the reader typed, so it does not widen to the
    # concept's other languages either -- the payload's `exact` says so.
    expander = _query_expander(
        query, enabled=expand and not adv.exact, ui_lang=ui_lang, senses=sense,
        cap=-1 if literal_cap else None,
    )
    seg_coverage: dict = {}  # R826 stage 4c: filled only when a text search ran over corpus segment files
    capped: dict = {}  # R864: filled when more articles match than the search ranks
    undated: dict = {}  # row 1055: filled when a publication range is set, with the undated matches it leaves out
    from src.analytics import corpus_files as _cf

    seg_before = _cf.snapshot()  # row 409: read before the search looks the segment set up
    articles, total = _query_articles(
        db,
        query=query,
        source=source,
        start_date=start_date,
        end_date=end_date,
        language=language,
        tags=tags,
        limit=limit,
        offset=offset,
        sort_by=sort_by,
        sort_dir=sort_dir,
        provenance=provenance,
        source_type=source_type,
        keyword_id=kw_id,
        expand=expander,
        adv=adv,
        time_browse=True,
        coverage=seg_coverage,
        capped=capped,
        undated_out=undated,
    )

    # Per-article keyword count for the displayed page only (a cheap mentions-only
    # lookup over <=`limit` ids); null per row when no keyword resolved.
    cmap = _keyword_counts(db, kw_id, [a.id for a in articles], where=_segment_where(articles))
    tmap = _top_keyword_terms(db, articles)
    results = [
        _article_row(a, keyword_count=cmap.get(a.id), top_terms=tmap) for a in articles
    ]
    _attach_title_translations(db, results, ui_lang)

    # Row 557: a corpus file this search could not read (or does not reach yet) leaves its matches out of the total, so the
    # total is a lower bound then too, exactly as at the cap. ``segments_unread`` counts the files that could not be read.
    seg_unread = _segments_unread(seg_coverage)
    # Row 409: no segment set was open for this read while segment files exist (closed for a restore or an encrypt, not yet
    # opened again, or an unread registry): their matches are left out, so the total is a lower bound too.
    seg_closed = not seg_coverage and _cf.read_missed_segments(seg_before)
    payload = {
        "total": total,
        # R864 (1), row 508: never shown as exact unless it is. At the cap the total counts the most
        # relevant matches only, a lower bound ("At least N results"); ``candidate_cap`` names the cap.
        "total_exact": not capped and _coverage_complete(seg_coverage) and not seg_closed,
        "limit": limit,
        "offset": offset,
        "results": results,
        "keyword_for_count": kw_term,
        "ordering": result_ordering(
            query if has_ranked_part(query) else None, sort_by, sort_dir, keyword_resolved=kw_id is not None,
            capped_at=capped.get("cap"), across_parts=_across_parts(seg_coverage),
            parts_capped=_parts_capped(seg_coverage),
        ),
    }
    if capped:
        payload["candidate_cap"] = capped["cap"]
    if undated:
        # Row 1055 (audit D4-4): a publication range cannot hold an article with no publication date. How many matched
        # everything else is said beside the total, never left silent ({"count": N | None, "exact": bool[, "reason"]}).
        payload["undated_left_out"] = undated
    if not adv.is_default:
        payload["advanced"] = adv.to_dict()
    if seg_coverage:
        # Only when segment files exist: how many were searched, and whether the merged matches passed the cap. The page
        # says "Searched N of M segments" only when N < M.
        payload["segments"] = seg_coverage
        payload["segments_unread"] = seg_unread
    elif seg_closed:
        # How many files is not known while the set is closed: at least one. No ``segments`` block: there is no coverage.
        payload["segments_unread"] = 1
    # Q605 = b: "did you mean", OFFERED beside the literal results -- the query above ran
    # exactly as typed, and this block only names a query the reader may click. Absent
    # when every word is a known keyword or the table has never been built.
    if query:
        try:
            from src.analytics.spell_index import did_you_mean

            dym = did_you_mean(db, query)
        except Exception:  # noqa: BLE001 - a suggestion must never fail the search it sits beside
            dym = None
        if dym is not None:
            payload["did_you_mean"] = dym
    # R1 honesty rail: expansion changed WHICH articles matched, so it is stated here and
    # rendered by default. Absent when no query term touched a ring -- an ordinary search
    # carries no extra weight.
    disclosure = expander.disclosure() if expander is not None else None
    if disclosure is not None:
        payload["cross_language"] = disclosure
    return payload


#: R864 (2), row 509: the exact counts running now, by token, each with its connection. A new count SUPERSEDES every older
#: one (its reader has moved on: the screen aborts the old request, but the server would run it to its deadline), so at
#: most ``_MAX_COUNTS_IN_FLIGHT`` = 1 count reads the store at a time. Superseding is ``interrupt()`` on the older
#: count's connection (``sqlite3_interrupt`` is thread-safe), repeated until that count has left, so a statement it
#: starts after the first interrupt is stopped too.
_COUNTS_LOCK = threading.Lock()
_COUNTS_IN_FLIGHT: dict[int, object] = {}
_COUNTS_SUPERSEDED: set[int] = set()
#: Stage 4f: each count's stop for the statements it runs on corpus segment files (an interrupt reaches the main file's
#: connection only). Set with the supersede, read by the count's ``OtherConnectionWatch``.
_COUNT_CANCELS: dict[int, threading.Event] = {}
_COUNT_TOKENS = itertools.count(1)
_MAX_COUNTS_IN_FLIGHT = 1


def _supersede_older_counts(raw: object, token: int) -> None:
    """Register a new count (``token``, from ``_COUNT_TOKENS``) on ``raw`` and stop every older one."""
    with _COUNTS_LOCK:
        for older, conn in _COUNTS_IN_FLIGHT.items():
            _COUNTS_SUPERSEDED.add(older)
            _interrupt_quietly(conn)
            if older in _COUNT_CANCELS:
                _COUNT_CANCELS[older].set()
        _COUNTS_IN_FLIGHT[token] = raw


def _interrupt_quietly(conn: object) -> None:
    with suppress(Exception):  # a connection already closed has nothing left to stop
        conn.interrupt()  # type: ignore[attr-defined]


def _count_watch(token: int, done: threading.Event) -> None:
    """Keep interrupting a superseded count until it has left (an interrupt with no statement running is a no-op)."""
    while not done.wait(0.05):
        with _COUNTS_LOCK:
            if token in _COUNTS_SUPERSEDED:
                conn = _COUNTS_IN_FLIGHT.get(token)
                if conn is not None:
                    _interrupt_quietly(conn)


class CountOverSegments(RuntimeError):
    """``_query_articles(count_all=True)`` could not count a corpus segment file (unreadable, closed, or a query no segment
    answers): the count is not made, never a lower bound called exact (stage 4f)."""


def _is_interrupt(exc: BaseException) -> bool:
    """Whether ``exc`` is SQLite's own interrupt (``SQLITE_INTERRUPT``, code 9), through SQLAlchemy's wrapper.

    Only that error is a supersede: a bad query, an I/O error or a damaged file in a superseded count is
    raised as it would be anywhere else, so it reaches the logs and the damage path. Read by the error CODE the
    driver attaches (sqlite3 and sqlcipher3 alike), never by the exception's words."""
    seen: set[int] = set()
    stack: list[object] = [exc]
    while stack:
        e = stack.pop()
        if not isinstance(e, BaseException) or id(e) in seen:
            continue
        seen.add(id(e))
        if getattr(e, "sqlite_errorcode", None) == _SQLITE_INTERRUPT:
            return True
        stack.extend((getattr(e, "orig", None), e.__cause__, e.__context__))
    return False


_SQLITE_INTERRUPT = 9  # sqlite3.h: "Operation terminated by sqlite3_interrupt()"


def _search_count_deadline_s() -> float:
    """How long the exact count of a capped search may run (OO_SEARCH_COUNT_DEADLINE_S, default 20 s)."""
    try:
        return max(0.5, float(os.getenv("OO_SEARCH_COUNT_DEADLINE_S", "20")))
    except (TypeError, ValueError):
        return 20.0


@app.get("/api/articles/count", response_model=dict)
@limiter.limit("100/hour")
def count_articles(  # plain def -> threadpool, as the search it completes
    request: Request,
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    provenance: str | None = None,
    source_type: str | None = None,
    expand: bool = True,
    ui_lang: str | None = None,
    sense: list[str] | None = Query(None),
    literal_cap: bool = Query(True),
    adv: AdvancedSearch = Depends(advanced_search_params),
    db: Session = Depends(get_db),
):
    """The EXACT total of the search ``/api/articles`` answered with a lower bound (R864 (2), row 509).

    The list ranks at most the 20,000 most relevant matches and says "At least N" past them; the screen then asks
    this, a second request off the page's path, for the real figure: every match, unranked and uncapped, through
    the same quarantine gate and filters as the list. ``total_exact: false`` with a ``reason`` means the count was
    not made (``timeout`` past the deadline, ``memory`` when the memory guard stopped it, ``segments`` when a corpus
    segment file could not be counted, ``superseded`` when a newer count replaced it: at most one count runs at a
    time), and the screen keeps the lower bound. With segment files the count covers every file (R826 stage 4f), each
    segment's statements under the same deadline and memory stop as the main file's."""
    provenance = (provenance or "").strip().lower() or None
    if provenance == "all":
        provenance = None
    source_type = (source_type or "").strip().lower() or None
    if source_type == "all":
        source_type = None
    if provenance is not None and provenance not in PROVENANCE_CLASSES:
        raise HTTPException(status_code=400, detail=f"provenance must be one of {sorted(PROVENANCE_CLASSES)}")
    _validate_date(start_date, "start_date")
    _validate_date(end_date, "end_date")
    from src.database.maintenance import MemoryShort, StatementTimeout, statement_deadline

    expander = _query_expander(
        query, enabled=expand and not adv.exact, ui_lang=ui_lang, senses=sense,
        cap=-1 if literal_cap else None,
    )
    seconds = _search_count_deadline_s()
    from src.analytics import corpus_files as _cf

    seg_cov: dict = {}  # row 409: filled when the count read the segment set
    seg_before: tuple[int, bool] | None = None
    try:
        raw = db.connection().connection.dbapi_connection
    except Exception:  # noqa: BLE001 - no raw connection (a test stub): the count runs, it just cannot be superseded
        raw = None
    token = next(_COUNT_TOKENS)
    cancel = threading.Event()
    done = threading.Event()
    watch = threading.Thread(target=_count_watch, args=(token, done), name="oo-count-supersede", daemon=True)
    superseded = False
    started = False
    try:
        # Registered inside the try, after everything it needs exists: whatever fails from here on, the finally takes
        # the token out again (a thread that cannot start included).
        with _COUNTS_LOCK:
            _COUNT_CANCELS[token] = cancel
        _supersede_older_counts(raw, token)
        watch.start()
        started = True
        with statement_deadline(db, seconds=seconds):
            seg_before = _cf.snapshot()  # row 409: read before the count looks the segment set up
            _rows, total = _query_articles(
                db, query=query, source=source, start_date=start_date, end_date=end_date, language=language,
                tags=tags, limit=1, offset=0, provenance=provenance, source_type=source_type,
                expand=expander, adv=adv, count_all=True, count_cancel=cancel, coverage=seg_cov,
            )
    except MemoryShort:
        return {"total": None, "total_exact": False, "reason": "memory"}
    except StatementTimeout:
        return {"total": None, "total_exact": False, "reason": "timeout", "deadline_s": seconds}
    except CountOverSegments:
        with _COUNTS_LOCK:
            superseded = token in _COUNTS_SUPERSEDED  # a segment stopped by the supersede, not one that could not be read
        if not superseded:
            return {"total": None, "total_exact": False, "reason": "segments"}
    except Exception as exc:
        with _COUNTS_LOCK:
            superseded = token in _COUNTS_SUPERSEDED and _is_interrupt(exc)
        if not superseded:
            raise
    finally:
        # Leave the register BEFORE anything else runs on this connection: an interrupt the watcher sends while a
        # statement is still counted would stop the rollback below too.
        done.set()
        with _COUNTS_LOCK:
            _COUNTS_IN_FLIGHT.pop(token, None)
            _COUNTS_SUPERSEDED.discard(token)
            _COUNT_CANCELS.pop(token, None)
        if started:
            watch.join(1.0)
    if superseded:
        db.rollback()  # the interrupted read's transaction; nothing was written
        return {"total": None, "total_exact": False, "reason": "superseded"}
    if not seg_cov and seg_before is not None and _cf.read_missed_segments(seg_before):
        # Row 409: no segment set was open for this count while segment files exist: not every file was counted.
        return {"total": None, "total_exact": False, "reason": "segments"}
    return {"total": total, "total_exact": True}


def _export_exact_total(db, **kw) -> int | None:
    """Row 1137 (R1080): the exact number of matches of a capped export, counted as ``/api/articles/count`` counts it (every
    match, unranked and uncapped, same gate and filters, under the same deadline); None when that count is not made (past
    the deadline, the memory guard, a corpus file not counted), so the file never states a guess. Any other error is
    raised, as count_articles raises it, so an erased data folder, a store switch or a damaged file reaches its own path
    rather than turning into a file with an empty column. Deliberately outside the one-count-at-a-time register: it is
    bounded by the same deadline and memory guard, runs only for a capped CSV export, and the export route is rate
    limited."""
    from src.analytics import corpus_files as _cf
    from src.database.maintenance import MemoryShort, StatementTimeout, statement_deadline

    seg_cov: dict = {}
    try:
        with statement_deadline(db, seconds=_search_count_deadline_s()):
            before = _cf.snapshot()
            _rows, total = _query_articles(db, limit=1, offset=0, count_all=True, coverage=seg_cov, **kw)
    except (MemoryShort, StatementTimeout, CountOverSegments):
        # No rollback, as count_articles: the count only read, and a rollback would expire the export's loaded rows (up to
        # the cap), each then read again one by one while the file is written.
        return None
    if not seg_cov and _cf.read_missed_segments(before):
        return None  # segment files exist and were not counted: not every file
    return int(total)


@app.get("/api/articles/export/ready", status_code=204)
async def export_ready(query: str | None = None, _here: None = Depends(refuse_cross_site_get)) -> None:
    """Whether an export asked for now would be made (row 1557): 204, or the refusal it would get for its query or because an export is already
    running. The page asks before it starts the download, because a browser gives a page no way to see why a download was refused. Async: it must
    answer while every shared thread is busy."""
    refuse_unsearchable(query)
    export_slots.claim(ARTICLES).release()


@app.get("/api/articles/export")
@limiter.limit("50/hour")
def export_articles(  # plain def -> threadpool (S2.5): export uses limit=None, so it
    # reads EVERY matching row; that synchronous codec work must never run on the event loop
    # (it would freeze the single worker for the whole export). Row 1356: the rows are read and
    # sent piece by piece, each piece in the threadpool too.
    request: Request,
    format: str = "csv",
    query: str | None = None,
    source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    language: str | None = None,
    tags: str | None = None,
    ids: str | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    provenance: str | None = None,
    source_type: str | None = None,
    expand: bool = True,
    ui_lang: str | None = None,
    sense: list[str] | None = Query(None),
    literal_cap: bool = True,
    # Row 1337: with one slot, another site's page could keep the person's own export out. First, so that refusing it waits for no thread.
    _here: None = Depends(refuse_cross_site_get),
    adv: AdvancedSearch = Depends(advanced_search_params),
    # Row 1337: one at a time, claimed BEFORE the session (a refused request never takes a connection), and ended when its reader has gone.
    slot: ExportSlot = Depends(export_slot(ARTICLES)),
    db: Session = Depends(get_db),
    reader: Reader = Depends(export_reader),
):
    """
    Export articles in CSV or JSON format with advanced filters.

    Q607 = a: this takes EVERY parameter ``/api/articles`` takes -- the same filters, the
    same cross-language controls, the same advanced set and the same sort -- and resolves
    them through the same ``_query_articles`` call, so the file holds exactly the ids of
    the filtered view, in its order. The order is stated in the envelope (``ordering``),
    as the X-OO-Query header of a CSV and inside the JSON wrapper.

    Parameters:
    - format: Export format (csv or json).
    - query: Boolean full-text search (same syntax as /api/articles).
    - source: Filter by source name.
    - start_date: Filter by start date (YYYY-MM-DD).
    - end_date: Filter by end date (YYYY-MM-DD).
    - language: Filter by language code (e.g., "en", "fr").
    - tags: Filter by source tags (comma-separated).
    - ids: An explicit comma-separated article-id set (a card-seeded or brushed corpus),
      same meaning as on /api/articles. WITHOUT this the export ignored the selection and
      wrote the WHOLE corpus: the id set never reached the query, so a reader exporting
      "the matched articles" of a 3-article corpus received every article they hold.
      Verified against the running app before the fix.
    """
    logger.info(f"Export request: format={format if format in ('csv', 'json') else '(other)'}, {query_shape(query)}")  # row 1237

    if format not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="Unsupported format. Use 'csv' or 'json'.")
    _validate_date(start_date, "start_date")
    _validate_date(end_date, "end_date")
    provenance = (provenance or "").strip().lower() or None
    if provenance == "all":
        provenance = None
    source_type = (source_type or "").strip().lower() or None
    if source_type == "all":
        source_type = None
    if sort_by is not None and sort_by not in _SORT_FIELDS and sort_by != _KEYWORD_COUNT_SORT:
        raise HTTPException(
            status_code=400,
            detail=f"sort_by must be one of {sorted(_SORT_FIELDS | {_KEYWORD_COUNT_SORT})}",
        )
    if provenance is not None and provenance not in PROVENANCE_CLASSES:
        raise HTTPException(
            status_code=400, detail=f"provenance must be one of {sorted(PROVENANCE_CLASSES)}"
        )
    # Resolved before the ordering is stated (row 481): the keyword_count order is applied
    # only when the query names a stored keyword, so the header says the order applied.
    kw_id, _kw_term = (None, None) if ids else _resolve_count_keyword(db, query)
    ordering = result_ordering(
        query if has_ranked_part(query) else None, sort_by, sort_dir, ids=bool(ids),
        keyword_resolved=kw_id is not None,
    )
    envelope_query = {
        "query": query, "source": source, "start_date": start_date, "end_date": end_date,
        "language": language, "tags": tags, "provenance": provenance,
        "source_type": source_type, "sort_by": sort_by, "sort_dir": sort_dir,
        **({} if expand else {"expand": "false"}),
        **{k: (",".join(map(str, v)) if isinstance(v, list) else v)
           for k, v in adv.to_dict().items()},
    }
    ordering_label = str(ordering["by"]) + (f" {ordering['direction']}" if ordering["direction"] else "")
    export_capped: dict = {}  # R864: filled when more articles match than the search ranks
    export_cov: dict = {}  # R1044: filled when segment files were searched
    export_where: dict[int, int] = {}  # row 1356: the segment file of each article one holds
    export_exact_total: int | None = None  # row 1137 (R1080): the "Matches Total" column, empty when not known
    reader.reads_from(db.connection().connection.driver_connection)
    ids_cut = False  # row 1137: an explicit id set longer than the export's bound

    if ids:
        # An explicit id set bypasses the filter query entirely, exactly as
        # search_articles does, and excludes quarantined articles for the same reason: an
        # explicit set must not resurface one. Order follows the request so an export
        # matches the list the reader was looking at. Bounded at 1000, the same bound.
        from src.analytics import corpus_files as _cf_ids
        from src.database import segment_search as _ss_ids

        ids_seg_before = _cf_ids.snapshot()  # row 1137: before the read, so a set opened and closed during it is seen
        asked = [int(x) for x in ids.split(",") if x.strip().lstrip("-").isdigit()]
        id_list = asked[:1000]  # the same parse and cut as search_articles (repeats kept), so the two lists agree
        shown = {
            i for (i,) in (
                db.query(Article.id)
                .filter(Article.id.in_(id_list), *_quarantine_gate(adv.include_quarantined), *_deletion_pending_gate(db))
                .all()
                if id_list
                else []
            )
        }
        article_ids: Sequence[int] = [i for i in id_list if i in shown]
        if provenance and article_ids:  # row 1335: the list narrows a fixed set by the "Show" choice, so its file does too
            of = {i: provenance_of(domain, kind) for i, domain, kind in (
                db.query(Article.id, Source.domain, Source.source_type).outerjoin(Source, Article.source_id == Source.id).filter(Article.id.in_(article_ids)))}
            article_ids = [i for i in article_ids if of.get(i) == provenance]
        # Row 1137 (R1080): an id set past the bound is cut (the file holds its first 1000 entries: a cap applied, unless
        # every entry past the bound repeats one already in); the file is the whole set only when nothing was cut and no
        # segment file exists (this path reads the main file only, so a set's articles in a part would be missing from
        # it). The total counts articles, so a repeated id counts once (the file keeps the repeat, as the list does).
        ids_cut = bool(set(asked[1000:]) - set(id_list))
        if (
            not ids_cut
            and _ss_ids.active() is None
            and not _cf_ids.segments_closed_with_files()
            and not _cf_ids.read_missed_segments(ids_seg_before)
        ):
            export_exact_total = len(set(article_ids))
    else:
        # limit=None -> export every matching row, faithful to the filter. The SAME call
        # /api/articles makes, with the same arguments, so the two cannot disagree.
        expander = _query_expander(
            query, enabled=expand and not adv.exact, ui_lang=ui_lang, senses=sense,
            cap=-1 if literal_cap else None,
        )
        from src.analytics import corpus_files as _cf_export

        export_seg_before = _cf_export.snapshot()
        article_ids, _total = _query_articles(
            db,
            query=query,
            source=source,
            start_date=start_date,
            end_date=end_date,
            language=language,
            tags=tags,
            limit=None,
            ids_only=True,  # row 1356: the rows are read as they are written
            where_out=export_where,
            offset=0,
            sort_by=sort_by,
            sort_dir=sort_dir,
            provenance=provenance,
            source_type=source_type,
            keyword_id=kw_id,
            expand=expander,
            adv=adv,
            capped=export_capped,
            coverage=export_cov,
        )
        if export_capped:
            if format == "csv":  # only the CSV file carries the figure: a JSON export does not wait for it
                export_exact_total = _export_exact_total(
                    db, query=query, source=source, start_date=start_date, end_date=end_date, language=language,
                    tags=tags, provenance=provenance, source_type=source_type, expand=expander, adv=adv,
                )
        elif _coverage_complete(export_cov) and not (not export_cov and _cf_export.read_missed_segments(export_seg_before)):
            export_exact_total = len(article_ids)  # every match of every file is in the file
        if _across_parts(export_cov):  # _parts_capped implies it
            ordering = result_ordering(
                query if has_ranked_part(query) else None, sort_by, sort_dir,
                keyword_resolved=kw_id is not None, across_parts=_across_parts(export_cov),
                parts_capped=_parts_capped(export_cov),
            )
        if export_capped:
            # R864 (3): the file says what the list says -- the rows are the most relevant matches only,
            # and a sort other than relevance ordered those only.
            ordering = result_ordering(
                query if has_ranked_part(query) else None, sort_by, sort_dir,
                keyword_resolved=kw_id is not None, capped_at=export_capped["cap"],
                across_parts=_across_parts(export_cov), parts_capped=_parts_capped(export_cov),
            )
    cap_note = (
        f"More articles match than the {export_capped['cap']} most relevant listed here."
        + (" " + str(ordering["cap_statement"]).replace("{n}", str(export_capped["cap"])) if ordering.get("cap_statement") else "")
        if export_capped else None
    )

    # Row 1137: "Cap Applied" says the search reached its cap (R864, as the headers say) or a chosen set was cut. The
    # search cap is reached before the structured filters run, so a filtered capped file can still hold every match;
    # "Matches Total" tells. The file is never called whole from the count: the rows are read apart from it, so
    # an equal number need not be the same articles (a delete in between could make it so).
    file_capped = bool(export_capped) or ids_cut
    from src.api import article_export

    # Row 1356: from here on nothing is held whole.
    def sent(pieces, **kwargs) -> MadeInPieces:
        # The maker keeps the slot until it has stopped, whoever ends it. Taken last: nothing between here and the answer can fail and leave it held.
        let_go = slot.hold() if isinstance(slot, ExportSlot) else (lambda: None)

        def release() -> None:
            reader.reads_from(None)  # before the connection goes back to the pool: the next one to use it is not interrupted
            try:
                db.close()
            finally:
                let_go()

        return MadeInPieces(pieces, reader, release, **kwargs)

    rows = article_export.rows_in_pieces(db, article_export.compact(article_ids), export_where, _load_articles_in_order, reader.check)
    if format == "csv":
        # Neutralize spreadsheet formula injection: ingested title/url/content are
        # attacker-controlled, so every cell is passed through csv_safe_cell (S-004).
        from src.utils.security import csv_safe_cell as _c

        header = [
            "ID",
            "Title",
            "URL",
            "Canonical URL",
            "Source",
            "Published At",
            "Language",
            "Content",
            "Hash",
            # Queue item 61, last so every earlier column keeps its place: the host the page was fetched from, after
            # its redirects (empty when not recorded).
            "Fetched From Host",
            # Row 457 (R847), after it for the same reason: the date the feed gave the item, only for an article whose
            # page gave none of its own ("Published At" stays the article's own date, empty when it has none).
            "Feed Entry Date (no date of its own)",
            # Row 1137 (R1080), last for the same reason: the file alone says whether it holds every match. "Cap
            # Applied" is true when the search reached its cap (the file holds the most relevant candidates only,
            # though filters may have left every match among them) or a chosen id set was cut at 1000 entries with
            # a new id past the bound; "Matches Total" is the exact number of matching articles when it could be
            # counted, empty otherwise.
            "Cap Applied",
            "Matches Total",
        ]
        cap_applied = "true" if file_capped else "false"
        matches_total = "" if export_exact_total is None else str(export_exact_total)

        def line(a) -> list:
            return [
                a.id,
                _c(a.title or ""),
                _c(a.url or ""),
                _c(a.canonical_url or ""),
                _c(a.source.name if a.source else ""),
                shown_moment(a.published_at) or "",
                _c(a.language or ""),
                _c(a.content or ""),
                _c(a.hash or ""),
                _c(a.fetched_host or ""),
                (feed_date_fields(a.published_at, a.feed_entry_published_at)["feed_entry_published_at"] or ""),
                cap_applied,
                matches_total,
            ]

        from src.utils.export_envelope import envelope_headers

        return sent(
            article_export.csv_pieces(rows, header, line),
            media_type="text/csv",
            headers={
                # R1080: a capped file says so in its name too.
                "Content-Disposition": "attachment; filename=" + ("articles-capped.csv" if file_capped else "articles.csv"),
                # Row 1259: the two columns' values on every response, so a file with no row (a filter that left none of the
                # capped candidates) still says it, beside its name. Never a row of its own: a row reads as an article.
                "X-OO-Cap-Applied": cap_applied,
                "X-OO-Matches-Total": matches_total,
                # Versioned export contract (WP2/RM-15): provenance travels as
                # headers so the CSV body stays plain columns.
                **envelope_headers(kind="articles", query=envelope_query),
                # The file's order, stated where the provenance travels (S05-01 S5).
                "X-OO-Ordering": ordering_label,
                # R864 (3): only when the matches passed the cap; absent otherwise, so the header set is as before.
                **({"X-OO-Candidate-Cap": str(export_capped["cap"]), "X-OO-Ordering-Note": cap_note} if cap_note else {}),
                # R1044 (row 1083): only when a relevance order was merged across corpus files; absent otherwise.
                **({"X-OO-Ordering-Parts": str(ordering["parts_statement"])} if ordering.get("parts_statement") else {}),
            },
        )

    # format == "json" (validated above). Versioned envelope (WP2/RM-15): the
    # list moves under "articles" inside a self-describing wrapper -- schema,
    # app version, generated-at, and the exact generating query.
    from src.utils.export_envelope import envelope

    def item(a) -> dict:
        return {
            "id": a.id,
            "title": a.title,
            "url": a.url,
            "canonical_url": a.canonical_url,
            "source": _source_label(a.source.name, a.source.domain) if a.source else "Unknown",
            "published_at": shown_moment(a.published_at),
            **feed_date_fields(a.published_at, a.feed_entry_published_at),
            "language": a.language,
            "content": a.content,
            "hash": a.hash,
            # Queue item 61: where the page was fetched from, after its redirects (null when not recorded).
            "fetched_host": a.fetched_host,
        }

    body = envelope(kind="articles", query=envelope_query, count=0, payload=None)
    head = {k: v for k, v in body.items() if k not in ("count", "articles")}  # both are written with the rows
    tail: dict = {"ordering": ordering}
    if cap_note:
        tail |= {"candidate_cap": export_capped["cap"], "cap_note": cap_note}
    return sent(article_export.json_pieces(rows, head, item, tail), media_type="application/json")


@app.get("/api/articles/{article_id}/view", response_class=HTMLResponse)
@limiter.limit("300/hour")
def view_article(request: Request, article_id: int, db: Session = Depends(get_db)):  # plain
    # def -> threadpool (S2.5): the reader runs per-call corpus aggregations (cited-link
    # citations, related-in-corpus, near-dup MinHash) + article decrypt; that synchronous
    # work must not run on the event loop and freeze the single worker during a page view.
    """Render the locally-stored copy of an article as a clean, offline reading page.

    Uses the text captured at ingest (no network), so it works fully offline and
    shows exactly what is in the corpus, with full provenance metadata. The links
    *this* article cites are listed with a co-citation signal ("also cited by N of
    your articles"). The only link that leaves the corpus is the original source,
    and it is rendered as an explicit, confirmed external action — opening it makes
    a live request from the user's machine, which a surveillance-conscious
    journalist must opt into knowingly.
    """
    import html as _html

    from sqlalchemy import func

    from src.database.models import ArticleLink
    from src.database.stand_in import not_a_stand_in_article, not_a_stand_in_article_id
    from src.utils.security import safe_href

    # A repair's stand-in article is a place-holder for a lost row, not an article that was stored: not found, as any unknown id is.
    a = db.query(Article).filter_by(id=article_id).filter(not_a_stand_in_article()).first()
    if a is None:
        raise HTTPException(status_code=404, detail="Article not found.")
    content = a.get_content() if hasattr(a, "get_content") else (a.content or "")
    paras = (
        "".join(f"<p>{_html.escape(line)}</p>" for line in content.split("\n") if line.strip())
        or "<p class='muted'>(no stored body)</p>"
    )

    title = _html.escape(a.title or "(untitled)")
    # Row 1469: stored text is DATA. The page's translator (i18n.js) looks every text node up among the interface's words, so a
    # headline, a name or a marked keyword equal to one ("confirmed", "World") was shown translated inside the article.
    # data-i18n-dyn keeps the translator out and, unlike translate="no", leaves a browser's own page translation alone.
    # The placeholders ("(untitled)", "(no stored body)") are the app's words and stay translatable.
    _title_attr = " data-i18n-dyn" if a.title else ""
    _body_attr = " data-i18n-dyn" if content.strip() else ""

    def _stored(value: str) -> str:
        return f"<span data-i18n-dyn>{_html.escape(value)}</span>"

    lang = _html.escape(a.language or "en")

    def _row(label: str, value: str | None) -> str:
        return f"<div class='mrow'><span>{label}</span><b>{value}</b></div>" if value else ""

    # Row 71: a name that is only a Wikidata identifier reads as the domain, the identifier on hover.
    from src.catalog.qid_labels import looks_like_bare_qid as _looks_like_bare_qid

    src_name = (
        (
            f"<span title='{_html.escape(a.source.name)}'>{_html.escape(a.source.domain)}</span>"
            if _looks_like_bare_qid(a.source.name) and a.source.domain
            else _stored(a.source.name)
        )
        if a.source
        else None
    )
    # Queue item 61: where the page was fetched from, after its redirects, and whether that is another site than the
    # source's (by registrable domain, as the quarantine host-mismatch report compares them: a source's own subdomain is its
    # site). Said beside the source's name, since that is the credit it qualifies, and in full with the capture facts.
    _src_domain = a.source.domain if a.source else None
    _off_site = off_the_source_site(a.fetched_host, _src_domain)
    # The words are their own text nodes, keyed in every locale (the page loads i18n.js, whose walker translates a text
    # node that matches a key), and the host and the domain sit in their own <code>, so they are never part of a key.
    if src_name and _off_site:
        src_name += (
            " <span class='muted'>· <span>Fetched from another site</span> "
            f"<code>{_html.escape(a.fetched_host or '')}</code></span>"
        )
    if a.fetched_host:
        _fetched_val = f"<code>{_html.escape(a.fetched_host)}</code>"
        if _off_site:
            _fetched_val += (
                " <span class='muted'>· <span>Not the source's site</span> "
                f"(<code>{_html.escape(_src_domain or '')}</code>)</span>"
            )
    else:
        _fetched_val = None
    published = _html.escape(a.published_at.date().isoformat()) if a.published_at else None
    if published is None and a.feed_entry_published_at is not None:
        # Row 457 (R847): the page gave no date of its own, so the date its feed gave the item is shown, flagged as the
        # feed's, with why on hover. Never shown bare: it is the feed's claim about the item, not the page's.
        published = (
            f"{_html.escape(a.feed_entry_published_at.date().isoformat())} <span class='muted feed-date' title='"
            f"{_html.escape(FEED_DATE_HOVER)}'>· <span>{_html.escape(FEED_DATE_LABEL)}</span></span>"
        )
    captured = a.created_at.date().isoformat() if a.created_at else None
    hash_short = (a.hash[:12] + "…") if a.hash else None
    safe_src = safe_href(a.url)

    # TWO metadata classes, clearly differentiated (maintainer-ruled 2026-06-11):
    # what the SOURCE asserted vs what THIS APP deduced (explicitly less reliable).
    # THE VERSION ANCHOR (S4, Wikipedia-as-a-living-source). A versioned source's
    # text is amendable, and the standing ruling is that the audit trail only means
    # something if a reader can see WHICH version they are looking at. The claim is
    # narrow and stated: this is the revision the STORED TEXT came from, which is
    # also the text every analytic on this page was computed over, because they are
    # recomputed through the one index_article hook whenever the text changes.
    #
    # NULL is NOT rendered as "unknown": an article with no anchor came from no
    # versioned source (or predates the column), and printing a blank version row
    # would invent a question that does not apply to a news article.
    # RESOLVED ONCE, for two different jobs. The version row needs it; so does the
    # licence notice below, and an article ingested from a DUMP carries no
    # ``source_revision`` while being Wikipedia text under exactly the same licence.
    # Computing it inside the version branch would have silently withheld the
    # attribution from every dump-ingested page.
    _ref = None
    try:
        from src.wiki.corpus import wiki_page_ref, wiki_version_ref

        _ref = wiki_page_ref(a.canonical_url or a.url or "")
        if _ref is None:
            # A held older VERSION added from the Wikipedia lane's search (R52) is keyed on
            # its own oldid address, and is Wikipedia text under the same licence.
            _ver = wiki_version_ref(a.canonical_url or a.url or "")
            _ref = (_ver[0], _ver[1]) if _ver else None
    except Exception as exc:  # noqa: BLE001 - the reader must never break on provenance
        log_failure(logger, "wiki page ref failed in reader", exc, level=logging.WARNING)

    version_row = ""
    if a.source_revision:
        _rev = _html.escape(a.source_revision)
        _bits = [f"<code>{_rev}</code>"]
        if _ref and a.source_revision.isdigit():
            # The revision AS PUBLISHED, on the wiki. An external link, so it goes
            # through the same confirm every other outbound link on this page does.
            _oldid = safe_href(
                f"https://{_ref[0]}.wikipedia.org/w/index.php?oldid={a.source_revision}"
            )
            if _oldid:
                _bits.append(
                    f"<a class='ext' href='{_html.escape(_oldid)}' target='_blank' rel='noopener'>"
                    "view this revision ↗</a>"
                )
        # THE WAY IN to the local history -- offered ONLY when this machine actually
        # holds tracked revisions for the page. A link to a history that does not
        # exist here is the dead-end shape: it looks like a capability and answers
        # nothing. A page ingested from a dump has no tracked revisions, and says so
        # rather than offering a door to an empty room.
        if _ref:
            try:
                from src.database.models import WikiPage

                _wp = (
                    db.query(WikiPage.id)
                    .filter(WikiPage.wiki == _ref[0], WikiPage.title == _ref[1])
                    .first()
                )
                if _wp:
                    _bits.append(
                        f"<a href='/?wikitc={int(_wp[0])}'>tracked changes on this machine</a>"
                    )
                else:
                    _bits.append(
                        "<span class='muted'>no tracked revisions stored here</span>"
                    )
            except Exception as exc:  # noqa: BLE001
                log_failure(logger, "wiki page lookup failed in reader", exc, level=logging.WARNING)
        version_row = _row("Version (this stored text)", " · ".join(_bits))

    source_rows = "".join(
        [
            _row("Source", src_name),
            _row("Published", published),
            _row("Author", _stored(a.author) if a.author else None),
            _row("Language", lang if a.language else None),
            version_row,
        ]
    )
    # App-deduced: capture facts + extracted event dates/locations + keywords.
    deduced_extra = []
    try:
        from src.timemap import datestore

        # Prefer the persisted (T12) date tags (article_mentioned_dates) — the
        # SAME stored rows the "Dates mentioned in this text" section already
        # reads, no recompute. A user-REJECTED tag is excluded from this compact
        # summary (rejected = "not a real date here"). Fall back to the live
        # extractor only when an article carries NO stored date tags.
        ds = [
            {"date": t["date"], "precision": t["precision"]}
            for t in datestore.for_article(db, a.id)
            if t.get("status") != "rejected" and t.get("date")
        ][:5]
        if not ds:
            from src.timemap.dateextract import extract_dates

            anchor = a.published_at.date() if a.published_at else None
            ds = extract_dates(content, anchor=anchor, language=a.language, limit=5)
        if ds:
            deduced_extra.append(
                _row(
                    "Event dates in text",
                    " · ".join(
                        f"{_html.escape(d['date'])} <span class='muted'>({_html.escape(d['precision'])})</span>"
                        for d in ds
                    ),
                )
            )
    except Exception as exc:  # noqa: BLE001 - extraction must never break the reader
        log_failure(logger, "date extraction failed in reader", exc, level=logging.WARNING)
    try:
        from src.timemap import whostore

        # Prefer the persisted T12 rows (article_mentioned_places) — consistent
        # with the corpus-wide WHERE (/api/insights/where), no recompute. Fall
        # back to the live extractor only when an article has NO stored rows
        # (older articles ingested before T12 persistence).
        locs = whostore.places_for_article(db, a.id, limit=5)
        if not locs:
            from src.timemap.locextract import extract_locations

            locs = extract_locations(content, source_country=a.country, limit=5)
        if locs:
            deduced_extra.append(
                _row(
                    "Places in text",
                    " · ".join(
                        _stored(loc["name"])
                        + (f" <span class='muted'>({_html.escape(loc.get('country') or '')})</span>" if loc.get("country") else "")
                        for loc in locs
                    ),
                )
            )
    except Exception as exc:  # noqa: BLE001
        log_failure(logger, "location extraction failed in reader", exc, level=logging.WARNING)
    try:
        from src.timemap import whostore

        # Prefer the persisted T12 rows (article_entities) — consistent with the
        # corpus-wide WHO (/api/insights/who), no recompute. Fall back to the
        # live extractor only when an article has NO stored rows.
        ents = whostore.entities_for_article(db, a.id, limit=5)
        if not ents["people"] and not ents["organizations"]:
            from src.timemap.entextract import extract_entities

            ents = extract_entities(content, limit=5)
        if ents["people"]:
            deduced_extra.append(
                _row(
                    "People in text",
                    " · ".join(
                        _stored(p["name"])
                        + (f" <span class='muted'>×{p['mentions']}</span>" if p["mentions"] > 1 else "")
                        for p in ents["people"]
                    ),
                )
            )
        if ents["organizations"]:
            deduced_extra.append(
                _row(
                    "Organizations in text",
                    " · ".join(
                        _stored(o["name"])
                        + (f" <span class='muted'>×{o['mentions']}</span>" if o["mentions"] > 1 else "")
                        for o in ents["organizations"]
                    ),
                )
            )
    except Exception as exc:  # noqa: BLE001
        log_failure(logger, "entity extraction failed in reader", exc, level=logging.WARNING)
    # Server IP (SOURCE IPs ruling, 2026-07-20): captured at fetch (web + newsletter
    # sender-IP) but never previously surfaced to a reader (verified gap: `server_ip`
    # absent from this file). Honest either way -- an IP shows with its capture reason
    # and the standing caveat; a Tor/proxy fetch shows "unavailable" + WHY (the socket
    # was the proxy, never a guessed origin) rather than a blank row.
    if a.server_ip:
        _ip_val = f"<code>{_html.escape(a.server_ip)}</code>"
        if a.server_ip_reason:
            _ip_val += f" <span class='muted'>({_html.escape(a.server_ip_reason)})</span>"
        _ip_val += (
            " <span class='muted'>— may be a relay/CDN edge; never proof of origin.</span>"
        )
    elif a.server_ip_reason:
        _ip_val = f"<span class='muted'>unavailable — {_html.escape(a.server_ip_reason)}</span>"
    else:
        _ip_val = None
    deduced_rows = "".join(
        [
            _row("Captured (downloaded)", _html.escape(captured) if captured else None),
            _row(
                "Region (from the source's catalog entry)",
                _html.escape(a.country or a.region or "") if (a.country or a.region) else None,
            ),
            _row("Fetched from (app-observed, after redirects)", _fetched_val),
            _row("Server IP (app-observed)", _ip_val),
            *deduced_extra,
            _row(
                "Content hash", f"<code>{_html.escape(hash_short)}</code>" if hash_short else None
            ),
        ]
    )
    version_note = (
        "<div class='mnote'>The version is the revision this stored text came from, "
        "and is what every measurement on this page was computed over — a later "
        "edit is not reflected here until the text is re-synced and re-indexed. "
        "It does not claim to be the newest revision on the wiki.</div>"
        if version_row
        else ""
    )
    meta_rows = (
        "<div class='mgrp'><h2>From the source</h2>"
        + (source_rows or "<div class='mrow muted'>—</div>")
        + version_note
        + "</div>"
        "<div class='mgrp deduced'><h2>Deduced by this app — less reliable</h2>"
        + (deduced_rows or "<div class='mrow muted'>—</div>")
        + "<div class='mnote'>Extractions are lexical candidates with snippet provenance — "
        "an event date, place, person or organization mentioned in the text, "
        "never a confirmed fact.</div></div>"
    )

    # AI-derived metadata (the unified ai_keyword lens) — a THIRD, clearly-labelled class
    # below the source/deduced groups: built-in or user-defined extractor output, stored as
    # ai_keyword rows of a named type, NEVER the trusted keyword index. Grouped by kind;
    # an article with no AI metadata renders nothing here (no clutter). The read is
    # side-effect-free and failure never breaks the article view.
    try:
        from src.ai_layer import store as _ai_store

        _ai_by_kind: dict[str, list[str]] = {}
        for _r in _ai_store.keywords_for_article(db, a.id):
            _ai_by_kind.setdefault(_r.kind or "keyword", []).append(_r.term)
        _ai_rows = "".join(
            _row(_html.escape(k), ", ".join(_stored(x) for x in v))
            for k, v in _ai_by_kind.items()
            if v
        )
        if _ai_rows:
            meta_rows += (
                "<div class='mgrp deduced ai-derived'><h2>AI-derived — unreliable</h2>"
                + _ai_rows
                + "<div class='mnote'>Generated by a local model from the article text — "
                "unverified candidates, never confirmed and never part of the trusted "
                "keyword index.</div></div>"
            )
    except Exception as exc:
        log_failure(logger, "AI metadata read failed in reader", exc, level=logging.WARNING)

    # Co-citation: the external links THIS article cites, each with how many distinct
    # articles in the corpus cite the same normalized URL (in-degree). > 1 means a
    # shared source — the "multiple articles point to the same link" signal.
    links = (
        db.query(ArticleLink)
        .filter_by(article_id=a.id, link_type="external")
        .order_by(ArticleLink.position)
        .all()
    )
    cite_items = []
    furniture_items = []
    # Row 68: a link most of THIS outlet's articles carry is its page furniture (an app badge, a subscription link), not a
    # citation; it is listed apart, with the counts that put it there (src/analytics/link_furniture.py).
    try:
        from src.analytics.link_furniture import outlet_link_shares

        shares = outlet_link_shares(db, a.source_id, [ln.normalized_url for ln in links[:40]])
    except Exception as exc:  # noqa: BLE001 - the reader never fails for the furniture count; every link is then listed
        log_failure(logger, "outlet furniture count failed in reader", exc, level=logging.WARNING)
        shares = {"source_articles": None, "carried_by": {}, "furniture": set(), "method": ""}
    # Row 214: a cited link to a paper this install keeps shows that paper's class and notices (local, medical.db);
    # a link whose paper is not kept here gets no mark at all (R750).
    try:
        from src.medical.reader_marks import link_marks, marks_html

        paper_marks = link_marks([ln.url or "" for ln in links[:40]])
    except Exception as exc:  # noqa: BLE001 - the reader never fails for the paper marks; the links are then unmarked
        log_failure(logger, "paper marks failed in reader", exc, level=logging.WARNING)
        paper_marks = {}
    for pos, ln in enumerate(links[:40]):
        safe_ln = safe_href(ln.url)
        if not safe_ln:
            continue
        if ln.normalized_url in shares["furniture"]:
            f_host = _html.escape((safe_ln.split("//", 1)[-1].split("/", 1)[0]).replace("www.", ""))
            furniture_items.append(
                f"<li><a class='ext' href='{_html.escape(safe_ln)}' rel='noopener noreferrer'>{f_host}</a>"
                f"<span class='muted'> · on {shares['carried_by'].get(ln.normalized_url, 0)} of this source's "
                f"{shares['source_articles']} articles</span></li>"
            )
            continue
        indeg = (
            db.query(func.count(func.distinct(ArticleLink.article_id)))
            .filter(ArticleLink.normalized_url == ln.normalized_url)
            .scalar()
            or 1
        )
        host = _html.escape((safe_ln.split("//", 1)[-1].split("/", 1)[0]).replace("www.", ""))
        label = (
            _html.escape(ln.link_text.strip()) if (ln.link_text and ln.link_text.strip()) else host
        )
        shared = (
            f"<span class='shared'>also cited by {indeg - 1} of your article(s)</span>"
            if indeg > 1
            else "<span class='muted'>only here</span>"
        )
        cite_items.append(
            f"<li><a class='ext' href='{_html.escape(safe_ln)}' rel='noopener noreferrer' data-i18n-dyn>{label}</a>"
            f"<span class='muted'> · {host}</span> {shared}"
            + (marks_html(paper_marks[pos]) if pos in paper_marks else "")
            + "</li>"
        )
    furniture_html = (
        f"<details class='cites-furniture'><summary class='muted' title='{_html.escape(shares['method'])}'>"
        f"{len(furniture_items)} link(s) that most of this source's articles carry (its page furniture) "
        "are not counted as citations</summary><ul>"
        + "".join(furniture_items)
        + "</ul></details>"
        if furniture_items
        else ""
    )
    cites_html = (
        "<section class='cites'><h2>Sources this article cites</h2>"
        + ("<ul>" + "".join(cite_items) + "</ul>" if cite_items else "")
        + furniture_html
        + "</section>"
        if cite_items or furniture_items
        else ""
    )

    # The label and its colon are ONE keyed frame, re-set in the reader's language by
    # reader.js (`paintOrigSource`) with the locale's own separator -- "Source originale :"
    # in French, a full-width colon in Chinese. "Original source: " was an untranslatable
    # text node welded to the link (click-through B16, V4). The span is the frame's host;
    # this English is what a reader sees only if the script does not run.
    orig_html = (
        "<span class='src-orig' data-i18n-dyn>"
        "Original source: <a class='ext src-link' href='"
        + _html.escape(safe_src)
        + f"' rel='noopener noreferrer'>{_html.escape(safe_src)}</a></span>"
        if safe_src
        else "<span class='muted'>No original (http/https) URL recorded.</span>"
    )

    # Source profile (the reader's "Source" tab): DESCRIPTIVE provenance from your
    # source catalogue + this source's footprint in YOUR corpus. Server-rendered
    # like Related/Links (no extra fetch). No score, no ranking, no credibility
    # verdict — reliability_score (operator-set, guarded) is deliberately NOT shown.
    src = a.source
    if src:
        src_footprint = (
            db.query(func.count(Article.id)).filter(Article.source_id == a.source_id).scalar() or 0
        )
        _place = " · ".join(
            p for p in (
                _html.escape(src.country) if src.country else None,
                _html.escape(src.region) if src.region else None,
            ) if p
        ) or None
        source_profile_rows = "".join(
            [
                _row("Name", _stored(src.name) if src.name else None),
                _row("Domain", f"<code>{_html.escape(src.domain)}</code>" if src.domain else None),
                _row("Place", _place),
                _row("Type", _html.escape(src.source_type) if src.source_type else None),
                _row("Language", _html.escape(src.language) if src.language else None),
                _row("Tags", _stored(src.tags) if src.tags else None),
                _row("In your corpus", f"{src_footprint:,} article(s) collected from this source"),
            ]
        )
        source_block = (
            "<section><h2>Source profile</h2>"
            "<div class='meta'>" + (source_profile_rows or "<div class='mrow muted'>—</div>") + "</div>"
            "<div class='mnote'>Descriptive provenance from your source catalogue — no score, no "
            "ranking, no credibility verdict. “In your corpus” counts what you have collected, "
            "not the source's total output.</div></section>"
        )
    else:
        source_block = (
            "<section><h2>Source profile</h2>"
            "<p class='muted'>No source is recorded for this article.</p></section>"
        )

    # Dates mentioned in the text — extracted, human-confirmable per-article tags.
    from src.timemap import datestore

    _amd_tags = datestore.for_article(db, a.id)
    _stcol = {"confirmed": "#3fb950", "rejected": "#e5484d"}

    def _amd_chip(t: dict) -> str:
        col = _stcol.get(t["status"], "var(--mut)")
        snip = _html.escape((t.get("snippet") or "")[:140])
        return (
            "<li style='padding:7px 0;border-top:1px solid var(--line)'>"
            f"<b>{_html.escape(t['date'])}</b> <span class='muted'>· {_html.escape(t['precision'])}</span> "
            f"<span style='color:{col};font-weight:600'>· {_html.escape(t['status'])}</span>"
            + (
                f"<div class='muted' style='font-size:13px;margin-top:2px' data-i18n-dyn>“…{snip}…”</div>"
                if snip
                else ""
            )
            + "<div style='margin-top:4px;display:flex;gap:6px'>"
            f"<button class='amd-act' data-id='{t['id']}' data-act='confirm' "
            "style='font:12px system-ui;padding:2px 9px;cursor:pointer'>confirm</button>"
            f"<button class='amd-act' data-id='{t['id']}' data-act='reject' "
            "style='font:12px system-ui;padding:2px 9px;cursor:pointer'>reject</button>"
            "</div></li>"
        )

    _amd_list = (
        (
            "<ul style='list-style:none;margin:0;padding:0;font:14px/1.5 system-ui,sans-serif'>"
            + "".join(_amd_chip(t) for t in _amd_tags)
            + "</ul>"
        )
        if _amd_tags
        else "<p class='muted' style='font:13px system-ui,sans-serif'>No date tags yet — extract to find dates this text mentions.</p>"
    )
    dates_section = (
        "<section class='cites'><h2>Dates mentioned in this text</h2>"
        "<p class='muted' style='font:13px/1.5 system-ui,sans-serif;margin:0 0 8px'>"
        "Dates the article refers to (extracted high-precision: explicit dates plus relative "
        "ones — yesterday, weekdays, a day and month with no year — resolved against the "
        "publication date; never bare years). Each is a candidate; confirm or reject. The "
        "date is <em>when the story refers to</em>, not when it was published.</p>"
        + _amd_list
        + "<div style='margin-top:8px'><button id='amd-extract' "
        "style='font:12px system-ui,sans-serif;padding:3px 11px;cursor:pointer'>"
        "Extract dates from this article</button></div></section>"
    )
    # The confirm / reject / extract clicks are wired by reader.js (it reads the article id
    # off .wrap[data-article-id]); this was an inline script block, moved so the CSP can drop
    # script-src 'unsafe-inline' (Q1127 = a).

    # Related in your corpus: other articles sharing the most keywords with this
    # one (maintainer feedback: read locally, then branch out by similarity --
    # source-agnostic). Reads KeywordMentionRead (the view over the table the real per-article
    # extraction chokepoint, src/analytics/store.py:index_article, writes) -- NOT the legacy
    # article_keyword_association table, which has zero writers anywhere in the
    # live ingest path and always yields an empty candidate set (P0 fix,
    # reader-dead-legacy-table-related). The candidate/ranking step below is an
    # id+count-only projection over keyword_mentions (no Article join, so no
    # per-candidate row decrypt); only the small, already-ranked final result set
    # (limit 8) is resolved to titles.
    related_html = ""
    _furniture_kw: set[int] = set()
    try:
        from src.analytics.outlet_furniture import outlet_furniture_keywords
        from src.database.derived_views import KeywordMentionRead

        my_kw = [
            r[0]
            for r in db.query(KeywordMentionRead.keyword_id).filter(
                KeywordMentionRead.article_id == a.id
            )
        ]
        # Field test 2026-11-14 row 67: a keyword on half or more of this source's articles is its
        # template's, not this story's, and ranked unrelated pages of the same site first.
        _furniture_kw = outlet_furniture_keywords(db, a.source_id, my_kw)
        my_kw = [k for k in my_kw if k not in _furniture_kw]
        if my_kw:
            ranked = (
                db.query(
                    KeywordMentionRead.article_id,
                    func.count(KeywordMentionRead.keyword_id).label("shared"),
                )
                .filter(
                    KeywordMentionRead.keyword_id.in_(my_kw),
                    KeywordMentionRead.article_id != a.id,
                    # The keyword mentions kept for a lost article stay in the table, so the stand-in (the place-holder a salvage copy writes at
                    # its id) would be offered as an article that shares keywords with this one: it is no article, and a link to it is not found.
                    # The condition sits BEFORE the limit, so the list keeps its 8 whenever the corpus has 8 real neighbours.
                    not_a_stand_in_article_id(KeywordMentionRead.article_id),
                )
                .group_by(KeywordMentionRead.article_id)
                .order_by(func.count(KeywordMentionRead.keyword_id).desc())
                .limit(8)
                .all()
            )
            if ranked:
                _rel_titles = {
                    rid: rtitle
                    for rid, rtitle in db.query(Article.id, Article.title).filter(
                        Article.id.in_([rid for rid, _shared in ranked])
                    )
                }
                items = "".join(
                    f'<li><a href="/api/articles/{rid}/view">'
                    f'{_stored(_rel_titles[rid]) if _rel_titles.get(rid) else "(untitled)"}</a>'
                    f' <span class="muted">— {shared} shared keyword{"s" if shared != 1 else ""}</span></li>'
                    for rid, shared in ranked
                )
                related_html = (
                    '<section><h2>Related in your corpus</h2>'
                    '<p class="muted">Ranked by shared extracted keywords — overlap counts, '
                    "not a similarity score. Keywords found on half or more of this source's "
                    "articles (from 10 articles up) are not counted. All links stay local.</p>"
                    f"<ul>{items}</ul></section>"
                )
    except Exception as exc:  # noqa: BLE001 - related list is optional, never breaks the reader
        log_failure(logger, "related-articles block failed", exc, level=logging.WARNING)

    # Tab panes always exist (consistent tab bar); an empty Related/Links pane
    # shows an honest empty state instead of vanishing.
    related_block = related_html or (
        "<p class='muted'>No related articles yet — they appear once this and "
        "other articles share extracted keywords.</p>"
    )
    links_block = cites_html or (
        "<p class='muted'>No external links are recorded in your stored copy.</p>"
    )

    # Inline "1 voice" near-dup badge (maintainer-ruled): flag when THIS article is
    # one of several NEAR-IDENTICAL copies in the corpus (= effectively one voice, not
    # independent confirmation). Bounded + honest: an exact comparison over
    # this article's most keyword-related neighbours (near-dups share many keywords),
    # never a corpus-wide scan here. The ≈N pill is a number (language-neutral); the
    # caption is a keyed string so i18n.js translates it to the UI language.
    #
    # Reads KeywordMentionRead, not the legacy (never-written) article_keyword_association
    # table (P0 fix, reader-dead-legacy-table-related — same root cause as the Related
    # block above). The ranking/candidate step is an id+count-only projection over
    # keyword_mentions (no Article join, so no per-candidate row decrypt just to count
    # shared keywords); only the resulting short-list of candidates is then resolved to
    # full Article rows for the text comparison, which -- unlike the ranking step --
    # genuinely needs body text and cannot be done as counts alone. The candidate cap is
    # 12 (down from an earlier 40): a true near-duplicate shares nearly ALL of an
    # article's extracted keywords, so it is reliably within the top handful by shared-
    # keyword count; this keeps the per-page-view decrypt cost bounded
    # (reader-dupbadge-n-plus-1-decrypt-risk) without weakening detection.
    dup_badge = ""
    try:
        from src.database.derived_views import KeywordMentionRead
        from src.signals.near_dup import near_duplicate_clusters

        _mk = [
            r[0]
            for r in db.query(KeywordMentionRead.keyword_id).filter(
                KeywordMentionRead.article_id == a.id
            )
            if r[0] not in _furniture_kw  # the template's keywords pick the template's pages (row 67)
        ]
        _cand = (
            [
                rid
                for rid, _shared in db.query(
                    KeywordMentionRead.article_id,
                    func.count(KeywordMentionRead.keyword_id).label("shared"),
                )
                .filter(
                    KeywordMentionRead.keyword_id.in_(_mk),
                    KeywordMentionRead.article_id != a.id,
                    # the same kept mentions, the same place-holder: never one of the "copies", and left out before the limit so the 12 hold
                    not_a_stand_in_article_id(KeywordMentionRead.article_id),
                )
                .group_by(KeywordMentionRead.article_id)
                .order_by(func.count(KeywordMentionRead.keyword_id).desc())
                .limit(12)
                .all()
            ]
            if _mk
            else []
        )
        if _cand:
            from src.analytics.outlet_furniture import outlet_repeated_shingles, strip_known

            docs = {str(a.id): ((a.title or "") + "\n" + strip_known(a.get_content() or ""))}
            titles: dict[str, str] = {}
            source_of = {str(a.id): a.source_id}
            for c in db.query(Article).filter(Article.id.in_(_cand)).all():
                docs[str(c.id)] = (c.title or "") + "\n" + strip_known(c.get_content() or "")
                titles[str(c.id)] = c.title or ""
                source_of[str(c.id)] = c.source_id
            # Field test 2026-11-14 row 67: text a source repeats on half or more of its recent pages is its
            # template, and twelve unrelated pages of one site read as copies of each other on it. Each PAIR is
            # compared without the text its sources repeat: two pages of one source without that source's set, two
            # pages of different sources without only what BOTH repeat, so a footer or a story one outlet learned
            # never splits or hides its copy at another (read-time; nothing stored). The ingest's own furniture list
            # is stripped on every side, as in the learning.
            res = near_duplicate_clusters(
                docs,
                threshold=0.7,
                group_of={d: sid for d, sid in source_of.items() if sid is not None},
                group_drop={sid: outlet_repeated_shingles(db, sid) for sid in set(source_of.values()) if sid is not None},
            )
            mine = next(
                (cl for cl in res.clusters if str(a.id) in cl.members and len(cl.members) >= 2),
                None,
            )
            if mine:
                others = [m for m in mine.members if m != str(a.id)][:8]
                lis = "".join(
                    f'<li><a href="/api/articles/{m}/view">{_stored(titles[m]) if titles.get(m) else "(untitled)"}</a></li>'
                    for m in others
                )
                dup_badge = (
                    '<div class="dup-badge" role="note">'
                    f'<span class="dup-pill">≈{len(mine.members)}</span> '
                    '<span class="dup-cap">Near-identical copies in your corpus — effectively one '
                    "voice, not independent confirmation. See Related.</span>"
                    f'<details><summary class="muted">Show the copies</summary><ul>{lis}</ul></details>'
                    "</div>"
                )
    except Exception as exc:  # noqa: BLE001 - the badge is optional, never breaks the reader
        log_failure(logger, "near-dup reader badge failed", exc, level=logging.WARNING)

    # Q726 = a: "the reader shows the CC BY-SA 4.0 attribution with a link to the page
    # history". VISIBLE BY DEFAULT, never behind a toggle -- it is a licence
    # obligation, and the informed-consent non-negotiable makes caveat-shaped text
    # visible anyway. The HISTORY link is the attribution: a wiki article has no
    # byline, and its authors ARE its edit history.
    #
    # Both links carry ``class="ext"``. This page's own external-link confirm (invariant
    # #7) asks for every link to another host, with the class or without. Their SHAPE under invariant #6 (a
    # local preview page first) is explicitly NOT this slice's to decide -- the
    # brief's section 6 lists it among what this slice may not settle -- so they match
    # the "view this revision" link the reader already had.
    licence_block = ""
    if _ref:
        try:
            from src.wiki.attribution import attribution as _attr

            _a = _attr(_ref[0], _ref[1], revision=a.source_revision)
        except Exception as exc:  # noqa: BLE001 - a licence notice must never break the reader
            log_failure(logger, "wiki attribution failed in reader", exc, level=logging.WARNING)
            _a = None
        if _a:
            _hist = _html.escape(safe_href(_a["history_url"]) or "")
            _lic = _html.escape(safe_href(_a["licence_url"]) or "")
            _page = _html.escape(safe_href(_a["page_url"]) or "")
            licence_block = (
                '<div class="licence" role="note">'
                "<b>Wikipedia text, reused under a free licence.</b> "
                "The authors are the page's editors — credited through its history. "
                f'<a class="ext" href="{_page}">the article on Wikipedia ↗</a> · '
                f'<a class="ext" href="{_hist}">page history (the authors) ↗</a> · '
                f'<a class="ext" href="{_lic}">{_html.escape(_a["licence"])} ↗</a>'
                '<div class="mnote">This licence covers the TEXT. Images on Wikipedia '
                "carry their own separate licences and are not stored here.</div>"
                "</div>"
            )

    doc = f"""<!DOCTYPE html><html lang="{lang}"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{(title[:40] + "…") if len(title) > 40 else title} · FOOS</title><style>
  .mgrp {{ margin:8px 0; padding:8px 10px; border:1px solid var(--line); border-radius:8px; }}
  /* h2, not h3: the groups follow the page's h1 directly (axe heading-order, a11y sweep V7, row 230). */
  .mgrp h2 {{ margin:0 0 6px; font-size:11px; text-transform:uppercase; letter-spacing:.05em; color:var(--mut); }}
  .mgrp.deduced {{ border-style:dashed; }}
  /* --warn is a light amber in the dark palette and a dark amber in the light one: the light reader drew
     this heading #f0a23a on white, below 4.5:1 (axe colour-contrast, row 160). */
  .mgrp.deduced h2 {{ color:var(--warn); }}
  .mnote {{ margin-top:6px; font-size:11px; color:var(--mut); }}
  :root {{ color-scheme: light dark; --ink:#0b0d10; --paper:#0e1116; --fg:#e7e9ee; --mut:#8b93a1;
    --line:#222833; --accent:#5ea0ff; --card:#141923; --warn:#f0a23a; }}
  @media (prefers-color-scheme: light) {{ :root {{ --paper:#faf8f4; --fg:#1a1d22; --mut:#6b7280;
    --line:#e4e0d8; --card:#fff; --accent:#2b6cd4; --warn:#8a4d0a; }} }}
  /* Bundled OFL reading serif (src/static/fonts) — local file, zero network. */
  @font-face {{ font-family:"Source Serif 4"; src:url("/static/fonts/SourceSerif4-Variable.woff2")
    format("woff2"); font-weight:200 900; font-display:swap; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; background:var(--paper); color:var(--fg);
    font: 18px/1.72 "Source Serif 4",Georgia,'Times New Roman',serif; }}
  .wrap {{ max-width: 760px; margin: 0 auto; padding: 28px 22px 80px; }}
  .crumb {{ font: 12px/1.4 system-ui,sans-serif; color:var(--mut); margin-bottom:18px;
    display:flex; gap:8px; align-items:center; }}
  .dot {{ width:7px; height:7px; border-radius:50%; background:var(--accent); display:inline-block; }}
  h1 {{ font-size: 30px; line-height: 1.22; margin: 0 0 14px; }}
  .meta {{ font: 13px/1.6 system-ui,sans-serif; background:var(--card); border:1px solid var(--line);
    border-radius:10px; padding:10px 14px; margin: 0 0 26px; }}
  .mrow {{ display:flex; justify-content:space-between; gap:14px; padding:3px 0; border-top:1px solid var(--line); }}
  .mrow:first-child {{ border-top:0; }}
  .mrow span {{ color:var(--mut); }} .mrow b {{ font-weight:600; text-align:right; }}
  code {{ font: 12px ui-monospace,Menlo,Consolas,monospace; color:var(--mut); }}
  article p {{ margin: 0 0 1.1em; }}
  .muted {{ color: var(--mut); }}
  .cites {{ margin-top: 34px; padding-top: 8px; }}
  .cites h2 {{ font: 600 14px system-ui,sans-serif; color:var(--mut); text-transform:uppercase;
    letter-spacing:.04em; margin: 0 0 8px; }}
  .cites ul {{ list-style:none; margin:0; padding:0; font: 14px/1.5 system-ui,sans-serif; }}
  .cites li {{ padding:6px 0; border-top:1px solid var(--line); }}
  .shared {{ color:var(--warn); font-weight:600; }}
  /* Row 214: the Papers subtab's badges on a cited link to a kept paper (app.css .med-badge). */
  .med-badge {{ display:inline-block; margin-inline-start:6px; padding:0 7px; border:1px solid var(--line);
    border-radius:999px; font: 12px/1.6 system-ui,sans-serif; }}
  .med-badge.med-retracted, .med-badge.med-notice-retraction {{ color:var(--warn); border-color:var(--warn); font-weight:600; }}
  .med-badge.med-notice-concern, .med-badge.med-notice-erratum, .med-badge.med-withdrawn {{ border-style:dashed; }}
  a {{ color: var(--accent); }}
  footer {{ margin-top: 40px; padding-top: 18px; border-top: 1px solid var(--line);
    font: 13px/1.6 system-ui,sans-serif; color: var(--mut); }}
  .src-link {{ font-weight:500; word-break:break-all; }}
  .ext-note {{ font-size:12px; }}
  .dup-badge {{ margin: 0 0 18px; padding:10px 14px; border:1px solid var(--warn);
    border-radius:10px; background:var(--card); font: 13px/1.5 system-ui,sans-serif; }}
  .dup-pill {{ display:inline-block; font-weight:700; color:var(--warn); margin-inline-end:6px; }}
  .dup-cap {{ color:var(--fg); }}
  .dup-badge details {{ margin-top:6px; }} .dup-badge ul {{ margin:6px 0 0; padding-inline-start:18px; }}
  /* Q726's licence notice. Its own border rather than the warning colour: a licence
     is an obligation being met, not a problem being reported. */
  .licence {{ margin: 0 0 18px; padding:10px 14px; border:1px solid var(--line);
    border-radius:10px; background:var(--card); font: 13px/1.6 system-ui,sans-serif; }}
  .licence b {{ color:var(--fg); }}
</style>
<link rel="stylesheet" href="/static/reader.css">
<!-- i18n engine: makes the reader follow the UI language (same localStorage as the
     SPA); auto-translates every keyed string + the dynamic reader.js panes. -->
<script src="/static/oo-token.js"></script>
<script src="/static/i18n.js" defer></script>
<script src="/static/reader.js" defer></script>
<script src="/static/ext-confirm.js" defer></script>
</head><body data-ext-confirm="article">
<div class="wrap" data-article-id="{a.id}">
  <!-- Landmarks (a11y sweep V5/V6, row 230): the crumb is the banner, the article and its views are the
       main region, and the footer is the page's contentinfo, so every part sits in a landmark. -->
  <header><div class="crumb"><span class="dot"></span> Open Omniscience · offline stored copy</div></header>
  <main>
  <h1{_title_attr}>{title}</h1>
  <nav class="rtabs" role="tablist" aria-label="Article views">
    <button class="rtab active" data-rtab="read" role="tab" aria-selected="true" tabindex="0">Read</button>
    <button class="rtab" data-rtab="summary" role="tab" aria-selected="false" tabindex="-1">Summary</button>
    <button class="rtab" data-rtab="translation" role="tab" aria-selected="false" tabindex="-1">Translation</button>
    <button class="rtab" data-rtab="keywords" role="tab" aria-selected="false" tabindex="-1">Keywords</button>
    <button class="rtab" data-rtab="mindmap" role="tab" aria-selected="false" tabindex="-1">Mindmap</button>
    <button class="rtab" data-rtab="sentiment" role="tab" aria-selected="false" tabindex="-1">Sentiment</button>
    <button class="rtab" data-rtab="subjectivity" role="tab" aria-selected="false" tabindex="-1">Loaded language</button>
    <button class="rtab" data-rtab="related" role="tab" aria-selected="false" tabindex="-1">Related</button>
    <button class="rtab" data-rtab="source" role="tab" aria-selected="false" tabindex="-1">Source</button>
    <button class="rtab" data-rtab="links" role="tab" aria-selected="false" tabindex="-1">Links</button>
  </nav>
  <section class="rpane" id="rp-read" role="tabpanel" aria-label="Read">
    <div class="meta">{meta_rows}</div>
    {dup_badge}
    {licence_block}
    <article{_body_attr}>{paras}</article>
    {dates_section}
  </section>
  <section class="rpane" id="rp-summary" role="tabpanel" aria-label="Summary" data-lazy="summary" hidden></section>
  <section class="rpane" id="rp-translation" role="tabpanel" aria-label="Translation" data-lazy="translation" hidden></section>
  <section class="rpane" id="rp-keywords" role="tabpanel" aria-label="Keywords" data-lazy="keywords" hidden></section>
  <section class="rpane" id="rp-mindmap" role="tabpanel" aria-label="Mindmap" data-lazy="mindmap" hidden></section>
  <section class="rpane" id="rp-sentiment" role="tabpanel" aria-label="Sentiment" data-lazy="sentiment" hidden></section>
  <section class="rpane" id="rp-subjectivity" role="tabpanel" aria-label="Loaded language" data-lazy="subjectivity" hidden></section>
  <section class="rpane" id="rp-related" role="tabpanel" aria-label="Related" hidden>{related_block}</section>
  <section class="rpane" id="rp-source" role="tabpanel" aria-label="Source" hidden>{source_block}</section>
  <section class="rpane" id="rp-links" role="tabpanel" aria-label="Links" hidden>{links_block}</section>
  </main>
  <footer>
    This is the copy captured at ingest — it does not change if the source is later edited or removed.
    <div style="margin-top:8px">{orig_html}</div>
    <div class="ext-note">Opening the source makes a live request from your machine; the site may see your visit. You'll be asked to confirm.</div>
  </footer>
</div>
</body></html>"""
    return HTMLResponse(content=doc)


#: Every key a row of the legacy bare-route listing carries. The allow-list IS the
#: projection contract: `fields` may only name one of these, so the parameter can
#: never become an arbitrary attribute read against the ORM row.
_SOURCE_ROW_FIELDS: tuple[str, ...] = (
    "id", "name", "domain", "rss_url", "rate_limit_ms", "enabled", "priority", "tags",
)


@app.get("/api/sources", response_model=list)
@limiter.limit("100/hour")
def list_sources(
    request: Request,
    limit: int | None = Query(None, ge=1, le=10000),
    offset: int = Query(0, ge=0),
    fields: str | None = Query(
        None,
        description=(
            "comma-separated subset of the row's own keys to return "
            f"({', '.join(_SOURCE_ROW_FIELDS)}); unknown names are refused, never ignored"
        ),
    ),
    db: Session = Depends(get_db),
):
    """List all available news sources with optional filters.

    LEGACY BARE ROUTE — kept, not removed, because both existing frontend
    callers (``app-sources.js``'s ``loadSources()`` and ``app-markets.js``'s
    ``loadMarketConfig()``) request this exact no-trailing-slash path expecting
    the FULL list back as a bare JSON array, to populate their source-picker
    dropdowns; neither passes ``limit``/``offset`` today. The actively
    maintained, richer, paginated sibling lives at ``/api/sources/`` (this
    router's own trailing-slash route never collided with it — a request for
    the bare path is an exact match here and is never redirected there).

    The defect this fixes: ``limit``/``offset`` were accepted by no parameter
    at all here, so a caller that DID pass ``?limit=5`` silently got every one
    of the 3,618 rows back anyway (audit 2026-09-08). They are now honoured
    when given. The default (no params) is UNCHANGED — every row, exactly as
    before — so neither existing caller regresses: capping the default here
    would silently truncate their dropdowns, the same silent-wrong-answer
    failure mode this app refuses to ship elsewhere.

    ``fields`` (2026-09-09) is the OTHER half of that finding, and it is a
    projection rather than a cap: the response still carries EVERY row, so no
    dropdown loses an entry — each row just carries only the keys the caller
    asked for. Measured on the live fixture (3,618 rows / 714,399 bytes):
    ``id,name,rss_url`` = 301,256 bytes (42.1%), ``id,name,domain`` = 255,660
    (35.7%). Both frontend callers now ask for their own three keys, and
    ``loadSources`` no longer runs at boot at all, so the boot cost of this
    route is zero rather than 98.8% of all boot API bytes.

    An unknown field name is REFUSED (400) rather than dropped. Silently
    ignoring an unrecognised query parameter is the exact defect the paragraph
    above records — shipping a second parameter that does it would be repeating
    it on the same route.
    """
    logger.info("List sources request (limit=%s offset=%s fields=%s)", limit, offset, text_said(fields))
    want: list[str] | None = None
    if fields is not None:
        want = [f.strip() for f in fields.split(",") if f.strip()]
        unknown = [f for f in want if f not in _SOURCE_ROW_FIELDS]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"unknown field(s) {sorted(set(unknown))}; this route serves "
                    f"{list(_SOURCE_ROW_FIELDS)}"
                ),
            )
        if not want:
            raise HTTPException(
                status_code=400,
                detail="fields= was given but named nothing; omit it for the whole row",
            )
    from src.database.stand_in import not_a_stand_in_source

    # a stand-in source (a place-holder a repair wrote for a lost one) is not a source the user saved: never listed
    # The eight columns the row serves, and no entity: ``Source`` has 24 columns, and a whole-catalogue read built an ORM object for each
    # of them (86,000 synthetic sources, measured on two boxes: the route is about 2.3-2.6x faster with these eight; audit A-025, item 30).
    query = (
        db.query(
            Source.id, Source.name, Source.domain, Source.rss_url, Source.rate_limit_ms, Source.enabled, Source.priority, Source.tags
        )
        .filter(not_a_stand_in_source())
        .order_by(Source.id.asc())
    )
    if offset:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)
    # The feed's login is shown as ***@ (R637); the stored URL is the one fetched.
    from src.ingest.fetch_verdict import shown_url

    rows = [
        {
            "id": s.id,
            "name": s.name,
            "domain": s.domain,
            "rss_url": shown_url(s.rss_url),
            "rate_limit_ms": s.rate_limit_ms,
            "enabled": s.enabled,
            "priority": s.priority,
            "tags": s.tags.split(",") if s.tags else [],
        }
        for s in query.all()
    ]
    if want is None:
        return rows
    return [{k: r[k] for k in want} for r in rows]


# In-app documentation. The UI's Help reader fetches these so the user can read
# the manual without leaving the (offline, loopback-only) app. Strictly a curated
# allow-list of repo docs — the slug never touches the filesystem path, so there
# is no traversal surface.
_DOCS: dict[str, dict[str, str]] = {
    "user-manual": {
        "file": "USER_MANUAL.md",
        "title": "User Manual",
        "blurb": "The complete guide: install, every tool, workflows, reference, and per-feature deep-dives.",
    },
    "quickstart": {
        "file": "QUICKSTART.md",
        "title": "Quickstart",
        "blurb": "The fastest path from install to your first results.",
    },
    "ethics": {
        "file": "ETHICS.md",
        "title": "Ethics, compliance & notices",
        "blurb": "The principles this tool upholds, plus licensing and attributions.",
    },
    "governance": {
        "file": "GOVERNANCE.md",
        "title": "Governance & acceptable use",
        "blurb": "What the tool is for, the dual-use red lines, and independence.",
    },
    "security": {
        "file": "SECURITY.md",
        "title": "Security",
        "blurb": "Threat model, local-first posture, and the security audit.",
        "english_only": "R751(b): changes almost daily",
    },
    "design": {
        "file": "DESIGN.md",
        "title": "Design",
        "blurb": "What the app is and isn't, the pillar map, and the GUI reasoning.",
    },
    "roadmap": {
        "file": "ROADMAP.md",
        "title": "Roadmap",
        "blurb": "Design memory, the phased plan + status, and open questions.",
        "english_only": "R751(b): changes almost daily",
    },
    "architecture": {
        "file": "ARCHITECTURE.md",
        "title": "Architecture",
        "blurb": "Database/config, the HTTP API map, and internationalisation.",
    },
    "contributing": {
        "file": "CONTRIBUTING.md",
        "title": "Contributing",
        "blurb": "How to contribute, and the (deliberately under-stated) versioning policy.",
    },
    "changes": {
        "file": "CHANGES.md",
        "title": "Changelog",
        "blurb": "What changed, release by release.",
        "english_only": "R751(b): changes almost daily",
    },
}
_DOCS_DIR = Path(__file__).parent.parent.parent / "docs"

# Translated documentation (maintainer-ruled 2026-06-10): community-perfectible
# drafts live in docs/i18n/<lang>/<FILE>. English stays authoritative; a missing
# translation falls back to English (same rule as the UI chrome). The lang code
# is validated against this pattern so it can never traverse the filesystem.
_LANG_RE = re.compile(r"^[a-z]{2}$")
#: The languages a translated draft may be served in: the UI's own locale files, English excepted. The requested code is
#: looked up here and the path is built from the TABLE's value, never from the request (CodeQL py/path-injection, #2157).
_DOC_LANGS: dict[str, str] = {
    p.stem: p.stem
    for p in sorted((Path(__file__).parent.parent / "static" / "locales").glob("*.json"))
    if p.stem != "en" and _LANG_RE.fullmatch(p.stem)
}


def _doc_path(meta: dict[str, str], lang: str | None) -> tuple[Path, str]:
    """The on-disk file for a doc in the requested language ('' = English).

    A document marked ``english_only`` (R751(b): CHANGES, SECURITY and ROADMAP, which change almost daily) is served in English
    whatever is asked and whatever lies in ``docs/i18n``: a translation would be out of date on arrival, and the reader says so.
    """
    if meta.get("english_only"):
        return _DOCS_DIR / meta["file"], "en"
    code = _DOC_LANGS.get(lang or "")
    if code is not None:
        candidate = _DOCS_DIR / "i18n" / code / meta["file"]
        if candidate.exists():
            return candidate, code
    return _DOCS_DIR / meta["file"], "en"


@app.get("/api/docs")
async def list_docs(lang: str | None = None) -> dict:
    """List the in-app documentation available to the Help reader."""
    return {
        "docs": [
            {
                "slug": slug,
                "title": meta["title"],
                "blurb": meta["blurb"],
                "available": (_DOCS_DIR / meta["file"]).exists(),
                "translated": _doc_path(meta, lang)[1] != "en" if lang else False,
                "english_only": bool(meta.get("english_only")),
            }
            for slug, meta in _DOCS.items()
        ]
    }


@app.get("/api/docs/{slug}")
async def get_doc(slug: str, lang: str | None = None) -> PlainTextResponse:
    """Return one whitelisted doc as raw Markdown (rendered client-side).

    ``?lang=fr`` serves ``docs/i18n/fr/<file>`` when a translation exists and
    falls back to the English original otherwise; the ``X-OO-Doc-Lang`` header
    states which one was actually served, so the reader can show an honest
    "translated draft — English is authoritative" banner.
    """
    meta = _DOCS.get(slug)
    if meta is None:
        raise HTTPException(status_code=404, detail=f"Unknown doc: {slug}")
    path, served_lang = _doc_path(meta, lang)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Doc not found on disk: {meta['file']}")
    headers = {"X-OO-Doc-Lang": served_lang}
    if meta.get("english_only"):
        # R751(b): the reader shows a visible line saying the document is kept in English only, in every language.
        headers["X-OO-Doc-English-Only"] = "1"
    return PlainTextResponse(path.read_text(encoding="utf-8"), headers=headers)


# Root endpoint to serve index.html
@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request):
    # Row 1470: the legal documents changed since this installation accepted them. The page that shows them (/unlock) says what
    # changed first, then comes back here with the query kept; "Not now" there ends the asking until the next start.
    from src.legal.consent import update_pending

    if update_pending():
        query = request.url.query
        return RedirectResponse(url="/unlock" + (f"?{query}" if query else ""), status_code=307, headers=_NO_STORE)
    return _index_page()


def _index_page() -> HTMLResponse:
    index_path = Path(__file__).parent.parent / "static" / "index.html"
    if index_path.exists():
        with open(index_path, encoding="utf-8") as f:
            return HTMLResponse(content=f.read(), status_code=200)
    else:
        return HTMLResponse(
            content="<h1>Welcome to Open Omniscience</h1><p>API is running.</p>",
            status_code=200,
        )


# The experimental "Desk" UI was retired (maintainer verdict 2026-06-10): ONE
# interface — the Console (see docs/DESIGN.md). Old bookmarks and launchers
# from earlier installs still hit this path, so redirect instead of 404ing.
@app.get("/desk", include_in_schema=False)
async def read_desk():
    return RedirectResponse(url="/", status_code=308)


# The investigation dashboard (0.0.8 WP9 / RM-20): a dedicated, URL-parameterised
# view a Home recipe card opens in a NEW browser tab (?view=<recipe>&<params>).
# Second page alongside the Console: same server, same corpus, no CDN.
@app.get("/investigate", response_class=HTMLResponse)
async def read_investigate():
    page = Path(__file__).parent.parent / "static" / "investigate.html"
    if page.exists():
        return HTMLResponse(content=page.read_text(encoding="utf-8"), status_code=200)
    return _index_page()


# The Task Manager opens in its OWN browser tab (top-bar #tm-open), so it can stay
# parked on the user's desktop while they work in the app (maintainer 2026-06-18).
# A read+control view over the existing /api/jobs · /api/scheduler · /api/system
# endpoints; same server, same corpus, no CDN.
@app.get("/tasks", response_class=HTMLResponse)
async def read_tasks():
    page = Path(__file__).parent.parent / "static" / "taskmanager.html"
    if page.exists():
        return HTMLResponse(content=page.read_text(encoding="utf-8"), status_code=200)
    return _index_page()


def install_signal_handlers() -> list[str]:
    """Route SIGHUP onto the same graceful path as SIGTERM, and record which signal
    initiated a stop. Returns the signal names actually registered.

    WHY SIGHUP (2026-09-02, S0.2). The advertised way to stop the app is "close this
    window" (scripts/launch.sh prints exactly that), and closing a terminal sends
    SIGHUP to its foreground process group -- which contains the server. uvicorn
    installs handlers for SIGINT and SIGTERM only, so SIGHUP kept the default
    disposition: the process died before the lifespan shutdown ran, the sentinel was
    never flipped, and the next boot reported an unclean end. A deliberate stop was
    being recorded as a crash.

    Ctrl-C (SIGINT) and the in-app power button (SIGTERM to self) were already clean
    and stay untouched -- this adds the one path that was not.

    Installed BEFORE uvicorn.run so uvicorn's own SIGINT/SIGTERM handlers, which it
    registers inside run(), still win for those two. The handler records the signal
    and then re-raises as SIGTERM, so there is exactly one graceful path rather than
    a second implementation of one."""
    import signal as _signal

    installed: list[str] = []

    def _graceful(signum, _frame):  # pragma: no cover - driven by a real signal
        name = _signal.Signals(signum).name
        try:
            from src.monitoring.forensics import note_stop_signal

            note_stop_signal(name)
        except Exception:  # noqa: BLE001 - never block a shutdown on forensics
            pass
        logger.info("received %s — shutting down gracefully", name)
        try:
            from src.ingest.download_retry import note_shutdown

            note_shutdown()  # row 840: a download retry due while uvicorn waits for the requests in flight starts nothing
        except Exception:  # noqa: BLE001 - never block a shutdown on a retry note
            pass
        # Hand over to the ONE graceful path (uvicorn's SIGTERM handler) rather than
        # tearing down here: two shutdown implementations drift.
        os.kill(os.getpid(), _signal.SIGTERM)

    for name in ("SIGHUP",):
        sig = getattr(_signal, name, None)
        if sig is None:  # pragma: no cover - Windows has no SIGHUP
            continue
        try:
            _signal.signal(sig, _graceful)
            installed.append(name)
        except (ValueError, OSError):  # pragma: no cover - not the main thread
            logger.debug("could not install a %s handler", name)
    return installed


def main() -> None:
    """Console entrypoint (``open-omniscience``).

    Subcommands:
      (none) / serve   Run the local web app (loopback only).
      doctor           Print a health-check report and exit.
      migrate-countries  Move the store's country codes to alpha-3 (app closed).

    Binds to loopback only by default: this is a single-user, local-first app and
    must never be exposed on a network interface (see PRODUCT_SYNTHESIS §0.3). Set
    OO_HOST/OO_PORT to override deliberately.
    """
    import sys

    argv = sys.argv[1:]
    if argv and argv[0] in ("doctor", "check", "--doctor", "--check"):
        from src.diagnostics import run_doctor

        sys.exit(run_doctor())
    if argv and argv[0] in ("-h", "--help", "help"):
        print(
            "Usage: open-omniscience [serve|doctor|panic|terms|accept-terms|migrate-countries] [--ephemeral]\n"
            "  serve        (default) run the local web app at http://127.0.0.1:8000\n"
            "  doctor       print a health-check report (Python, data, db, LLM, launcher)\n"
            "  panic        irreversibly wipe the app's data folder, the one the app itself uses (asks to confirm)\n"
            "               --yes  no question;  --both  erase both data folders when there are two\n"
            "               (in a script give both: --yes --both)\n"
            "  migrate-countries  move the store's country codes to alpha-3 (app CLOSED; --estimate reads only)\n"
            "  terms        show the legal documents to accept (docs/legal/) and the consent status\n"
            "  accept-terms record explicit acceptance of the legal documents (asks to confirm)\n"
            "  --ephemeral  run on a temporary data folder, erased when the session ends\n"
        )
        return
    if argv and argv[0] in ("terms", "show-terms"):
        _terms_cli()
        return
    if argv and argv[0] in ("accept-terms", "accept"):
        _accept_terms_cli(force=("--yes" in argv or "-y" in argv))
        return
    if argv and argv[0] == "panic":
        _panic_cli(force=("--yes" in argv or "-y" in argv), one_of_both="--one-of-both" in argv)
        return
    if argv and argv[0] == "migrate-countries":
        from src.backup.country_migration import main as _migrate_countries

        sys.exit(_migrate_countries(argv[1:]))
    if "--ephemeral" in argv or os.getenv("OO_EPHEMERAL") == "1":
        _run_ephemeral([a for a in argv if a != "--ephemeral"])
        return
    _serve()


def _panic_cli(*, force: bool, one_of_both: bool = False) -> None:
    """Wipe the data dir from the CLI (confirmed unless --yes). R809: a marked data drive that is not there is a failure, said
    as one, with exit status 2 (1 when it went away during the erase); never a traceback and never "wiped". An erase that was not
    agreed to ends with 2; one that found nothing to erase, may be incomplete, or left a library of this install, says so and ends with 3."""
    import sys

    from src.paths import data_dir_path
    from src.safety import crypto_erase, panic_wipe
    from src.safety.crypto_erase import (
        CORPUS_ENCRYPTION,
        _plain_sentence,
        plaintext_store_sentences,
        separate_store_sentences,
    )
    from src.safety.data_scope import in_use_not_there, named_places, stores_in
    from src.safety.other_servers import left_sentence
    from src.safety.wipe_marker import WipeRunning, elsewhere

    def refused(pid: int) -> None:
        print(f"NOTHING WAS DONE: an emergency wipe of this data folder is still running (process {pid}). Run this again when that process has ended.")
        sys.exit(3)

    target = data_dir_path()  # named, never made or checked: data_dir() raises when the marked drive is not there (R809)
    if (at_it := elsewhere(target)) is not None:
        refused(at_it)
    from src.api import _panic_precheck

    was_there = _panic_precheck.target_was_there  # an unmarked drive that is not connected: what is erased elsewhere is never "wiped" for it
    named = named_places()
    left, notes = ([], []) if one_of_both else _library_elsewhere(target)
    not_there = [] if one_of_both else in_use_not_there([target])
    for line in [*notes, *([] if force else [*left, *not_there])]:  # before anything is erased: what goes with it, and what it will not reach
        print(line)
    if not force:
        try:
            main_db = crypto_erase._resolve(None).get("main_db")
        except Exception:  # noqa: BLE001 - the notice below is then said, never skipped on a doubt
            main_db = None
        notice = crypto_erase.first_page_only_notice(main_db, check=True)  # row 610: before the question, never only after
        if notice:
            print(notice)
        try:
            ans = input(f"Irreversibly wipe the app's data under {target}, and the app's log files? Type 'wipe' to confirm: ")
        except (EOFError, KeyboardInterrupt, UnicodeDecodeError):
            print("\nERASE FAILED: nothing was erased, because nobody confirmed it. Run this in a terminal, or add --yes.")
            sys.exit(2)
        if ans.strip().lower() != "wipe":
            print("Aborted. Nothing was erased.")
            sys.exit(2)
    main_db = _main_db_file()
    # R818 (a): said as the body rewrite of an unencrypted main database starts; information only, nothing to answer.
    crypto_erase.plain_rewrite_notice = lambda: print(crypto_erase.plain_notice_now, flush=True)
    try:
        report = panic_wipe(confirm=True)
    except WipeRunning as exc:
        refused(exc.pid)
    if report.get("drive_absent"):
        # R809: a failure state. What was erased elsewhere (stores kept outside the data folder, the passphrase in memory) is said
        # apart, and nothing reassures: the keys are on the drive, so nothing erased here makes it unreadable.
        print("ERASE FAILED: " + report["limit"])
        print(f"Files erased outside the data drive: {report['files_wiped']} of {report['files_seen']}.")
        if (logs_line := crypto_erase.audit_logs_sentence(report)):
            print(logs_line)  # row 1238: the log folder is outside the data drive
        if report.get("corpus_encryption") in CORPUS_ENCRYPTION:
            print(CORPUS_ENCRYPTION[report["corpus_encryption"]])  # R819 (4): only for a main database the erase reached
        for line in plaintext_store_sentences(report):  # R815 (2): the plaintext main database, never in the count above
            print(line)
        if report.get("plaintext_store"):
            print(_plain_sentence(report.get("encrypted_corpus")))  # R815 (3) / R819: plaintext, or could not be determined
        for line in separate_store_sentences(report):
            print(line)
        sys.exit(2)
    nothing = not report.get("files_wiped") and not report.get("plaintext_store") and not report.get("separate_stores") and not report.get("drive_lost")
    # a database outside the folder that was erased is what the erase was for: the folder not being there is then no failure
    # (only the unused default folder: a recorded or named one that is not there may be on a drive that is not connected)
    there = was_there or (main_db is not None and not os.path.lexists(main_db) and _is_unused_default(target))
    kept_db = main_db is not None and not report.get("drive_lost") and os.path.lexists(main_db)
    if kept_db:
        print(f"ERASE FAILED: the library's file is still there: {main_db}. Close every program that uses it and run this again.")
        print(f"Other files erased: {report['files_wiped']} of {report['files_seen']} under {report['data_dir']}.")
    elif not there and not report.get("drive_lost"):
        print(f"ERASE FAILED: {target} is not there now, so nothing in it was erased. If you erased it before, nothing is left in it. "
              "If it is on a drive that is not connected, your data is still on that drive.")
        print(f"Files erased outside it: {report['files_wiped']}.")
    elif nothing:
        seen = report.get("files_seen") or 0
        print("ERASE FAILED: " + (f"none of the {seen} files under {report['data_dir']} was erased." if seen else
                                  f"nothing of this app's data was found under {report['data_dir']}, so nothing there was erased."))
    elif not report.get("drive_lost"):  # R809: a drive that went away is never "wiped"; its sentence leads report["limit"] below
        print(f"Wiped {report['files_wiped']}/{report['files_seen']} files under {report['data_dir']}.")
    if (logs_line := crypto_erase.audit_logs_sentence(report)):
        print(logs_line)  # row 1238 (R1112): the log folder, and by name what is still there
    if report.get("corpus_encryption") in CORPUS_ENCRYPTION:
        print(CORPUS_ENCRYPTION[report["corpus_encryption"]])  # R819 (4): encrypted, not encrypted, or could not be determined
    for line in plaintext_store_sentences(report):  # R815 (2): the plaintext main database outside the folder, never in "Wiped"
        print(line)
    for line in separate_store_sentences(report):  # row 1610: the other databases that were not encrypted, one line each
        print(line)
    if report.get("scope") == "app-only":
        # R711: a folder the app does not own keeps everything that is not the app's, and the folder itself.
        print(f"The data folder is not the app's own ({report.get('scope_reason')}): only the app's files were removed; "
              f"{len(report.get('left_untouched') or [])} other entries and the folder were left.")
        if report.get("left_common_names"):
            print("Also left, because the name is common and may be yours: " + ", ".join(report["left_common_names"]))
    if report.get("after_erase_failures"):
        print("The erase completed; these steps after it failed: " + ", ".join(report["after_erase_failures"]))
    # R792: only "none" is a clean erase; the other two are said in plain words, never folded into the line above.
    holder = report.get("other_holder", "unknown")
    if holder == "held":
        print("THE ERASE MAY BE INCOMPLETE: another program had the database open during the erase, and it may have "
              "written the database's key material back to the disk. Close that program or restart the computer; overwriting the "
              "disk's free space after that may reach what it wrote, but not reliably on SSDs or copy-on-write file systems.")
    elif holder != "none":
        print("The erase could not check whether another program had the database open. If one did, the erase may be "
              "incomplete: close such a program or restart the computer.")
    if (servers_line := left_sentence(report)):
        print(servers_line)  # row 1493
    if report.get("partially_overwritten"):
        # R797 (row 332): a rewrite that stopped short (disk reserve, error) is "partially overwritten", never destroyed.
        print("THE ERASE MAY BE INCOMPLETE: some files were only partially overwritten before they were deleted "
              f"(files: {report['partially_overwritten']}; {report.get('partial_bytes_done', 0)} of "
              f"{report.get('partial_bytes_known', 0)} bytes): the rewrite stopped to keep free disk space, or on an error.")
    if report.get("not_overwritten"):
        # Row 332, Revision 3: files it could not overwrite at all, apart from the partial ones and those in unlisted folders.
        print(f"THE ERASE MAY BE INCOMPLETE: some files could not be overwritten before they were deleted (files: "
              f"{report['not_overwritten']}; the app log names them).")
    if report.get("unlisted_folders"):
        # R798: the files in a folder the erase could not list were never checked.
        print(f"THE ERASE MAY BE INCOMPLETE: it could not list {report['unlisted_folders']} of the folders it was to erase, so it "
              "could not check the files in them. Make those folders readable (the app log names them), then run the wipe again.")
    if report.get("mounts_left"):
        # Row 1326: mounted inside the data folder from another place: not removed, and named.
        print("THE ERASE MAY BE INCOMPLETE: these are mounted inside the data folder from another place, so they were not "
              "removed, and only files known by the app's own names were erased in them: " + ", ".join(ascii(p) for p in report["mounts_left"][:20])
              + (f" and {len(report['mounts_left']) - 20} more" if len(report["mounts_left"]) > 20 else ""))
    if report.get("scope") == "data-folder" and report.get("removed") is False and not report.get("folder_back") and not report.get("drive_lost"):
        print("The data folder itself could not be removed, so something may be left in it: check it and remove it by hand.")
    if report.get("folder_back"):
        # R802 (5): measured after the wipe's last log line.
        print("THE ERASE MAY BE INCOMPLETE: the data folder existed again when the erase ended, although the erase had removed it: "
              "something recreated it afterwards. Restart the app, then run the wipe again.")
    print(report["limit"])
    if report.get("drive_lost"):
        sys.exit(1)  # R809: the data drive went away during the erase (its sentence leads report["limit"] above)
    if not one_of_both:
        left, _notes = _library_elsewhere(target, after=True, named=named)
        left += not_there
    for line in left:
        print("THE ERASE IS NOT COMPLETE: " + line)
    # row 1610: a database kept apart that was not overwritten in full and deleted (its own line above says why)
    short = any(st.get("state") != "overwritten" or st.get("reason") or not st.get("deleted") for st in report.get("separate_stores") or [])
    if short:
        print("THE ERASE MAY BE INCOMPLETE: a database kept apart from the library, named above, was not overwritten in full and deleted.")
    doubt = short or holder == "held" or bool(servers_line) or any(report.get(k) for k in (
        "partially_overwritten", "not_overwritten", "unlisted_folders", "mounts_left", "folder_back"))
    if report.get("scope") == "data-folder" and not nothing and not kept_db and stores_in(target) != []:
        doubt = True
        print(f"THE ERASE IS NOT COMPLETE: files of the app are still in {target}.")
    if nothing or kept_db or left or doubt or not there:
        sys.exit(3)


def _is_unused_default(target: Path) -> bool:
    """``target`` is this install's default data folder, and neither ``oo.env`` nor the environment names a folder."""
    from src.launch_env import DATA_DIR
    from src.paths import LAUNCH

    return LAUNCH.recorded is None and not LAUNCH.file_unreadable and not os.environ.get(DATA_DIR) and not target.is_symlink()


def _main_db_file() -> Path | None:
    """The main database's file, when there is one before the erase; None when that cannot be told."""
    from src.safety import crypto_erase

    try:
        found = crypto_erase._resolve(None).get("main_db")
        return Path(found) if found is not None and os.path.lexists(found) else None
    except Exception:  # noqa: BLE001 - the erase's own report is then all there is to go by
        return None


def _library_elsewhere(target: Path, *, after: bool = False, named: list | None = None) -> tuple[list[str], list[str]]:
    """What an erase of ``target`` leaves on this install, in the folder it records or in the default one: ``(left, notes)``.
    ``left``: a library, keys or another store, which makes the erase not complete. ``notes``: what is only good to know. ``after``:
    asked again once the erase ran, when a folder inside ``target`` has gone with it; ``named`` is then what
    :func:`src.safety.data_scope.named_places` answered before it. Named only, never erased."""
    from src.launch_env import holds_library, inside, may_hold_library, same_folder
    from src.paths import APP_DIRNAME, LAUNCH
    from src.safety.data_scope import (
        folder_scope,
        named_places,
        named_places_left,
        owned_names,
        stores_in,
    )

    left: list[str] = []
    notes: list[str] = []
    if LAUNCH.file_unreadable:
        left.append(f"{LAUNCH.file} records where this install keeps its data and could not be read, so it is not known whether "
                    f"{target} is that folder.")
    for folder, called in ((LAUNCH.recorded, f"the data folder recorded in {LAUNCH.file}"), (LAUNCH.default, "the default data folder")):
        if folder is None or same_folder(folder, target):
            continue
        within = inside(folder, target) and not folder_scope(target)["broad"]  # a shared folder is never erased whole
        stores = stores_in(folder)
        if within and not after:
            if folder.is_dir():
                notes.append(f"{folder}, {called}, is inside {target} and is erased with it.")
        elif stores:
            what = "is also a library" if holds_library(folder) else "are also keys, databases, notes or copies of the app"
            left.append(f"there {what} in {folder}, {called}, and this erase does not touch it.")
        elif stores is None or (folder == LAUNCH.recorded and not within and may_hold_library(folder, LAUNCH.drive_id)):
            left.append(f"{folder}, {called}, could not be looked into (its drive may not be connected), so a library there may be left.")
        elif not after and owned_names(folder):
            notes.append(f"{folder}, {called}, holds no library. The app's small files there, such as its error list, are not erased: "
                         "add --both to erase them too.")
    if (others := named_places_left(named_places() if named is None else named, [target], before=not after)):
        left.append(f"{LAUNCH.file} also names {', '.join(others)}, which this start does not use, and this erase does not touch it.")
    if "XDG_DATA_HOME" in LAUNCH.left_aside:
        for _name, place in LAUNCH.elsewhere:
            if place.name == APP_DIRNAME and not same_folder(place, target) and stores_in(place) != []:
                left.append(f"there is also data of the app in {place}, where scripts/launch.sh keeps it, and this erase does not touch it.")
    return left, notes


def _terms_cli() -> None:
    """Show the legal documents and the current local acceptance status."""
    from src.legal.consent import consent_status, notice_text

    print(notice_text())
    status = consent_status()
    if status["update"] and status["accepted_version"]:
        old, new = status["accepted_version"], status["current_version"]
        print(f"Statut : version {old} acceptée le {status['accepted_at']} ; version {new} pas encore acceptée. / "
              f"Status: version {old} accepted; version {new} not accepted yet.")
    elif status["required"]:
        print("Statut : NON accepté sur cette machine. / Status: NOT accepted on this machine.")
    else:
        print(
            f"Statut : accepté (version {status['accepted_version']}, "
            f"le {status['accepted_at']}). / Status: accepted."
        )


def _accept_terms_cli(*, force: bool) -> None:
    """Record explicit acceptance of the legal documents from the CLI.

    Interactive by design (asks the user to type a confirmation) -- it only runs
    when the user invokes ``accept-terms`` deliberately, never during ``serve``.
    """
    from src.legal.consent import CONSENT_DOC_VERSION, notice_text, record_consent

    print(notice_text())
    if not force:
        ans = input(
            "Pour accepter ces documents, tapez 'j'accepte' (ou 'accept') : "
        )
        if ans.strip().lower() not in ("j'accepte", "jaccepte", "accept", "i accept"):
            print("Acceptation annulée. / Acceptance cancelled.")
            return
    record = record_consent(CONSENT_DOC_VERSION, actor="cli")
    print(
        f"Accepté et enregistré localement (version {record['version']}, "
        f"{record['accepted_at']}). / Recorded locally."
    )


def _run_ephemeral(argv: list[str]) -> None:
    """Run the app against a throwaway data folder, erased however the session ends (:mod:`src.safety.ephemeral`)."""
    from src.safety import ephemeral

    ephemeral.run(argv)


#: The event loop the server runs on (R642): the stdlib's, whose resolves and connects go through the patched ``socket`` calls the
#: airplane guard relies on. ``"auto"`` would pick uvloop, which does neither.
SERVER_EVENT_LOOP = "asyncio"


#: The fixed words of the refusal (R642): names no loop class, path or setting beyond the two ways to start correctly.
SERVER_EVENT_LOOP_REFUSAL = (
    "Open Omniscience refuses to start on this event loop: airplane mode's network guard covers only Python's own asyncio loop. "
    "Start the app with its own launcher, or pass --loop asyncio to uvicorn."
)


#: Set by the lifespan once its loop check passed (R644); never by anything else.
_serving_loop_checked = False

#: Set by ``_ServingGate`` once it has logged its refusal, so a closed gate writes one error line, not one per request.
_serving_gate_logged = False

#: The fixed words of the serving gate's 503 (R644). Two causes share them: a start that skipped the app's own startup, and a guard
#: that startup could not install (its own ERROR line names that one).
SERVING_GATE_REFUSAL = (
    "Open Omniscience is not serving requests: airplane mode's network guard is not in place, because the app was started without "
    "its own startup or the guard could not be installed (the log says which). Start the app with its own launcher."
)


def _serving_gate_open() -> bool:
    """R653: :func:`_serving_preconditions_hold`, with a check that raises read as a closed gate: the fixed 503 and no exception
    text, never the catch-all 500 quoting it. The class alone is logged."""
    try:
        return _serving_preconditions_hold()
    except Exception as exc:  # noqa: BLE001 - any failure to establish the facts is a closed gate
        global _serving_check_failure_logged
        if not _serving_check_failure_logged:  # once, as the gate's own refusal line
            _serving_check_failure_logged = True
            logger.error("the serving gate's check failed (%s): the gate stays closed", type(exc).__name__)
        return False


_serving_check_failure_logged = False


def _serving_preconditions_hold() -> bool:
    """R644: the lifespan's loop check ran, and airplane mode's guard is armed. The guard half is waived only by
    ``OO_AIRPLANE_SOCKET_GUARD=0``, the operator's documented opt-out, where the boot itself never arms it; the loop half is never
    waived. ``OO_NO_SCHEDULER=1`` waives neither (R646): the boot arms the guard under it too."""
    # The flag says a lifespan passed the check somewhere in this process; the loop serving THIS request is checked too, so a second
    # server started on another loop with --lifespan off after it cannot ride on the first one's check (security read A).
    import asyncio as _asyncio

    if not _serving_loop_checked or not _event_loop_is_stdlib(_asyncio.get_running_loop()):
        return False
    if os.getenv("OO_AIRPLANE_SOCKET_GUARD", "1") == "0":
        return True
    from src.ingest.airplane import is_armed, removed_while_installed

    # A real socket call written back over a patched one leaves both flags set with that call unguarded (security reads A and B on #1901).
    return is_armed() and not removed_while_installed()


def _event_loop_is_stdlib(loop: object) -> bool:
    """True only for the stdlib's own asyncio loops (R642): selector or proactor, defined in ``asyncio``. uvloop, or any other loop,
    is not -- its resolves and connects may bypass the airplane socket guard."""
    return type(loop).__module__.split(".", 1)[0] == "asyncio"


def _serve() -> None:
    # Hold this process's core dumps to nothing BEFORE anything else (2026-10-06): the key of an unlocked store is in this
    # process's memory, and a native crash writes that memory out as a dump, to a file or a handler that keeps it. Not an
    # option and not a launcher line (a shell cannot set the one value that works); ``src/monitoring/core_guard.py``
    # says what the limit is, why, and what it does not cover. The boot record names the mechanism that held. In the same
    # call, every log handler that exists (the last-resort one, which writes to ``stderr`` until the error journal is
    # installed, included) is put behind the passphrase filter, and every one built afterwards.
    try:
        from src.monitoring.secret_scrub import guard_process

        guard_process()
    except Exception as exc:  # noqa: BLE001 - a guard that cannot be engaged never blocks startup; the boot record says so
        log_failure(logger, "could not engage the core-dump guard", exc, level=logging.DEBUG)

    # Row 1336: whose session this folder's records belong to, before anything below writes to it. uvicorn runs the whole start before it tries the port, so a second
    # launch used to close the running session's records, find the port taken and stamp them "clean", which hid a later crash. The same address again, and
    # answering: say so and end, status 0 (the launcher opens the browser on the running one). Another address is a second server, which R176 allows.
    host = os.getenv("OO_HOST", "127.0.0.1")
    port = int(os.getenv("OO_PORT", "8000"))
    from src.monitoring.forensics import claim_session

    try:
        running = claim_session(host, port, say=lambda text: print(text, flush=True))
    except KeyboardInterrupt:  # Ctrl-C while it waits for the other one: nothing has been started
        raise SystemExit(130) from None
    if running is not None:
        print(f"Open Omniscience is already running at http://{host}:{port} (process {running['pid']}). Nothing was started.")
        return

    # The boot reading of the -wal, before anything opens the store (since row 1076 the lifespan's background open does, after the server
    # starts): that connection makes a new -wal or deletes the leftover one, so a later reading would describe this process and not the
    # previous end.
    try:
        from src.monitoring.forensics import take_boot_wal_reading

        take_boot_wal_reading()
    except Exception as exc:  # noqa: BLE001 - the lifespan takes it instead
        log_failure(logger, "could not take the boot -wal reading", exc, level=logging.DEBUG)

    import uvicorn

    # Arm the native crash trace next (2026-09-26): a SIGSEGV/SIGABRT anywhere from
    # here on -- the startup seeding included -- leaves every thread's stack in
    # diagnostics/crash_trace.log for the next boot to report. Best-effort by design.
    try:
        from src.monitoring.exit_evidence import arm_crash_trace

        arm_crash_trace()
    except Exception as exc:  # noqa: BLE001 - a crash recorder never blocks startup
        log_failure(logger, "could not arm the crash trace", exc, level=logging.DEBUG)

    # First-run legal notice (non-blocking): point the user at the documents to
    # accept. Acceptance itself happens via the web UI modal or `accept-terms`;
    # this never blocks startup (see docs/legal/IMPLEMENTATION_NOTES.md).
    try:
        from src.legal.consent import needs_acceptance, notice_text

        if needs_acceptance():
            print(notice_text())
    except Exception:  # noqa: BLE001 - a notice must never break startup
        pass
    # R711: in the terminal too, before the server starts, for an operator who launched from one.
    try:
        from src.paths import data_dir as _scope_dir
        from src.safety.data_scope import startup_warning

        _scope_note = startup_warning(_scope_dir())
        from src.launch_env import notice as _folder_notice
        from src.paths import LAUNCH as _launch

        for _note in (_scope_note, _folder_notice(_launch)):
            if _note:
                import sys as _sys

                print(f"WARNING: {_note}", file=_sys.stderr)
    except Exception:  # noqa: BLE001 - a notice must never break startup
        pass

    # Row 1076 (audit D5-6): the store is no longer opened and seeded HERE, before the server listens. That made a store's first
    # boot answer nothing for its whole ``init_db`` (12 s at 10k articles, 55 s at 100k), and the lifespan did the same work again
    # (``run_deferred_startup``: ``init_db``, then the catalogue seeding under OO_AUTOSEED). The lifespan now runs it in a background
    # thread for a real launch, and the opening gate answers meanwhile.
    # Row 1237 (R1111) via row 1255: past search text out of api.log here, in the server's own start path, never at import (the
    # lifespan does it for a server started another way).
    try:
        from src.utils.logging_config import scrub_api_log_for_server

        scrub_api_log_for_server()
    except Exception as exc:  # noqa: BLE001 - the clean-up never blocks startup; the next start tries again
        log_failure(logger, "could not clean past search text out of the api log", exc)

    global _BOOT_IN_BACKGROUND
    _BOOT_IN_BACKGROUND = True

    if host not in ("127.0.0.1", "localhost", "::1"):
        # Row 1068 (R1029): said plainly. The API never checks who is asking, so a bind beyond loopback hands the whole app to the network.
        logger.warning(
            "OO_HOST=%s binds the app beyond this computer. The app has no login and never checks who is asking: every device "
            "that can reach %s:%d gets full control of it, including reading the corpus, changing settings, restoring a backup "
            "and erasing the data. Use 127.0.0.1 unless every device on that network is yours.",
            host, host, port,
        )
    install_signal_handlers()
    from src.monitoring.win_power import install as _install_win_power

    _install_win_power()  # Windows only: console close / logoff / shutdown take the graceful path; a checkpoint before sleep
    # uvicorn ends a SIGTERM stop by putting the handler it found back and raising the signal again; with the default one the
    # process dies at once, past a snapshot still being written (0.5.1 item 41). Installed before uvicorn.run so it is the one put back.
    from src.api.database import install_stop_signal_cleanup

    install_stop_signal_cleanup()
    # A graceful-shutdown deadline (S0.2). Without one, uvicorn waits indefinitely for
    # in-flight requests -- and this app has requests that legitimately run for
    # minutes (a cold alerts compute measured 558 s in the field: an unreproduced field
    # observation, store size and date not recorded; docs/testing/PERF_FIGURES_REMEASURE_2026-11-14.md, item (b)). A logout SIGTERM
    # arriving during one of those left the app waiting until logind SIGKILLed it,
    # which skips the lifespan shutdown entirely and reads as a crash on the next
    # boot. 30 s is long enough for an ordinary request and short enough to lose the
    # race with nothing.
    try:
        # loop="asyncio", never uvicorn's "auto" (R642): uvicorn[standard] installs uvloop and "auto" picks it, and uvloop resolves and
        # connects in libuv's C code, past every point the airplane socket guard patches (src/ingest/airplane.py) -- an async client on
        # this loop would egress with airplane mode engaged (security read B of R639 reached a non-loopback listener that way). The
        # guarantee outweighs uvloop's speed.
        uvicorn.run(
            app, host=host, port=port, timeout_graceful_shutdown=30, log_config=uvicorn_log_config(), ws="none", loop=SERVER_EVENT_LOOP
        )
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:
        # An exception that escaped the server loop ends the process WITHOUT the
        # lifespan shutdown, so it reads as a crash on the next boot -- and its
        # traceback went only to the launcher window. Keep it (2026-09-26).
        from src.monitoring.exit_evidence import note_fatal_exception

        note_fatal_exception(exc)
        raise
    finally:
        from src.api import control_lane

        control_lane.finish_wipes(lambda text: print(text, flush=True))  # row 1337


# Row 1119: memory snapshots name the route TEMPLATE a request thread is serving (never a value of the request). Here,
# after the last route of this module, so the map is built once at startup with every route in it.
from src.monitoring import route_frames as _route_frames  # noqa: E402

_route_frames.set_app(app)


if __name__ == "__main__":
    # ``python -m src.api.main`` (and ``--ephemeral``, which relaunches itself that way) runs THIS
    # file as ``__main__``, so a runtime ``from src.api.main import ...`` elsewhere (insights.py's
    # ``_query_articles``) would execute it a SECOND time under its real name and die on the
    # Prometheus ``DuplicateTimeseries``: a 500 on the graph, from a launch that otherwise looks
    # fine. One module, two names: later imports find the running one.
    import sys as _sys

    _sys.modules.setdefault("src.api.main", _sys.modules["__main__"])
    if "src.api" in _sys.modules:  # ``import src.api; src.api.main`` finds it too
        _sys.modules["src.api"].main = _sys.modules["__main__"]  # type: ignore[attr-defined]
    main()
