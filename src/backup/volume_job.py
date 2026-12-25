"""Pausable task-manager job for the large volume+parity backup/restore (slice 1c).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The streaming volumes + Reed-Solomon parity (1a/2) + the artifact create/restore (1b)
are the engine. This wraps them in ONE background job (mirrors FolderBackupManager) so a
6 GB build/restore runs off the request thread, reports progress, and is cancellable.
State is IN-MEMORY; a module-level singleton makes it visible across requests + /api/jobs.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any, NamedTuple

from src.backup import restore_marker, runlog
from src.backup.newsletter_export import NewsletterFilterRefused

# Module-level, not lazy: _on_prog fires once per merged article (~700k times on
# a large import), and even a sys.modules lookup does not belong on that path.
# runlog imports nothing but stdlib at module scope, so this cannot cycle.
from src.monitoring import sentence, storage_events

# The passphrase never reaches a status, a log record or the run journal through a caught exception: every
# handler below writes its text through these (stdlib only, so this cannot cycle either).
from src.monitoring.secret_scrub import (
    exception_text,
    held_during,
    log_failure,
    record_text,
    record_traceback,
)

_LOG = logging.getLogger(__name__)


# "Progress everywhere" (field-feedback Session A §4 item 2): run_restore's
# internal stage names (src/backup/merge.py) mapped onto the phase-string
# vocabulary _uxVolPhase already understands on the frontend. "merge"/
# "reindex" alias to the EXISTING "merging"/"reindexing" phases (whose own
# granular progress_cb/reindex_progress_cb immediately overwrite this coarse
# ping with real N-of-M data) rather than introducing near-duplicate names;
# every other stage gets its own honest, distinct phase name.
_STAGE_TO_PHASE = {"merge": "merging", "reindex": "reindexing"}

# The manager's OWN phases, emitted before run_restore is ever entered. They come
# first in the user-visible phase count, so run_restore's stage positions are
# offset by exactly this many (field ruling 2026-07-29 item 17: the remaining
# phase count must be visible, and it must be REAL -- a restore's true phase total
# is these plus run_restore's own plan, which itself varies with commit /
# reindex_imported).

_RESTORE_MANAGER_PHASES: tuple[str, ...] = ("verifying", "reassembling")

# THE IMPORT DOES NOT BLOCK ON THE RE-INDEX (2026-08-03, implementing the standing
# 2026-07-29 ruling 1/2: "defer the re-index off the blocking import path -- YES",
# "the re-index is AUTONOMOUS + VISIBLE").
#
# THE FIELD RUN THAT FORCED IT. A 650 MB import: all eighteen stages -- verify,
# reassemble, merge, SWAP -- finished in 118.6 s and the corpus was committed and
# safe. The post-swap re-index then ran 3.02 HOURS, reached 41%, and the operator
# killed it. So the import a user waited three and a half hours for had actually
# been complete, on disk, after two minutes. It was wearing the re-index's clock.
#
# Nothing here makes the re-index faster. It stops being the IMPORT's problem: the
# restore ends at the swap, and the already-existing, already-resumable
# ``reindex-resume`` background job drains the backlog with its own progress, its
# own Stop, and its own durable per-article watermark.
#
# SAFE BY CONSTRUCTION, not by luck -- run_restore already anticipated this flag:
#   * the corpus-epoch bump has an explicit branch for reindex_imported=False;
#   * keyword_counter_reconcile is deliberately UNCONDITIONAL, "outside the
#     reindex_imported branch", because the drift comes from the MERGE;
#   * quarantine_scan works off the batch's merged_rows ids, not off keywords.
# And under the option-(a) ruling a not-yet-re-indexed article simply has no
# mentions, which every analytics path already honours structurally -- so deferring
# shows an incomplete corpus, never a WRONG one.
#
# The honesty cost is that "import finished" no longer means "fully indexed", so the
# report says so and carries the pending count. OO_IMPORT_DEFER_REINDEX=0 restores
# the old blocking behaviour.
def defer_reindex() -> bool:
    return (os.getenv("OO_IMPORT_DEFER_REINDEX", "1").strip() or "1") != "0"


def hand_off_reindex(report: dict) -> None:
    """State the deferral in the report, and start the drain.

    TWO THINGS, and the first is the one that must never be dropped. "Import
    finished" no longer means "fully indexed", so the report SAYS so and carries the
    real pending count -- otherwise deferring would trade a visible three-hour wait
    for an invisible incomplete corpus, which is strictly worse. ``reindex_backlog``
    keeps "could not read" distinct from "nothing pending", so an unreadable backlog
    is reported as unreadable rather than as zero.

    Then it starts the existing ``reindex-resume`` job. That job already owns the
    durable watermark, the batching, the parallel precompute, the progress and the
    Stop -- this is only the caller. Best-effort by design: if it cannot start (one
    is already running, which is the common case in an import QUEUE), the backlog is
    still recorded and the job remains startable from the UI, so the work is deferred
    but never lost.
    """
    try:
        from src.backup.merge import reindex_backlog

        bk = reindex_backlog()
    except Exception as exc:  # noqa: BLE001 - a committed import must never fail on its own epilogue
        log_failure(_LOG, "could not read the re-index backlog after import", exc, level=logging.WARNING)
        bk = {"available": False, "reason": "see server log"}

    report["reindex_deferred"] = {
        "deferred": True,
        "why": (
            "The import is complete and committed. Re-indexing the imported articles "
            "runs in the background so it never blocks the import; until it finishes "
            "those articles carry no keywords and are absent from analytics."
        ),
        "articles_pending": bk.get("articles_pending") if bk.get("available") else None,
        "pending_unreadable_reason": None if bk.get("available") else bk.get("reason"),
        "job": "reindex-resume",
    }

    pending = report["reindex_deferred"]["articles_pending"]
    # Row 422 P6: a commit that left its counter sweep to the drain needs the drain even with no article pending,
    # because only its closing sweep reconciles the counters and closes the R22 marker.
    counters_owed = bool((report.get("keyword_counters") or {}).get("left_to_drain"))
    if counters_owed and pending is None:
        # The drain reads the backlog first and stops on an unreadable one, before its closing sweep: the sweep it was
        # owed runs here instead, as it did before row 422 P6, so the counters are not left estimated until a restart.
        _sweep_counters_here(report)
        counters_owed = False
    if not pending and not counters_owed:
        # Nothing to drain, or nothing we could READ. Starting a job in either case is
        # pointless work whose only visible effect is a failure in the log -- and on the
        # unreadable branch it would also imply we knew there was work, which we do not.
        report["reindex_deferred"]["started"] = False
        report["reindex_deferred"]["start_detail"] = (
            "nothing pending" if pending == 0 else "the backlog could not be read"
        )
        return

    # NOT INSIDE AN IMPORT RUN'S EXCLUSIVE WINDOW. The queue takes ONE window across
    # every item precisely so the machine belongs to the import; starting a
    # CPU-heavy parallel drain after item 1 would put competing work back on it for
    # the remaining items -- the same mistake, in the opposite direction, as the
    # 2026-07-24 finding that a pause must gate every entry point starting equivalent
    # work. So this follows the shape ``resume_after_exclusive_operation`` already
    # uses: nested calls record and return, and the window itself drains once at the
    # end (:meth:`ImportQueueManager._run`).
    try:
        from src.scheduler.runner import exclusive_window_open

        nested = exclusive_window_open()
    except Exception:  # noqa: BLE001 - never let a courtesy check fail a committed import
        nested = False
    if nested:
        report["reindex_deferred"]["started"] = False
        report["reindex_deferred"]["start_detail"] = (
            "this import is one item of a run; the drain starts once the whole run ends"
        )
        return

    started, detail = start_reindex_drain()
    if not started and _drain_running():
        # Row 383: a start asked for during the import was made as it ended, so the drain is already running: the report says so,
        # never "not started" beside a running drain.
        started, detail = True, None
    report["reindex_deferred"]["started"] = started
    if detail:
        report["reindex_deferred"]["start_detail"] = detail


def _sweep_counters_here(report: dict) -> None:
    """Run the closing counter sweep in the import itself (``finish_deferral``: whole, closing the R22 marker only when
    complete). Never raises: an incomplete sweep leaves the marker open and the counters estimated."""
    kc = report.setdefault("keyword_counters", {})
    try:
        from src.analytics.store import finish_deferral
        from src.database.session import session_scope

        with session_scope() as s:
            out = finish_deferral(s)
        kc["reconciled"] = bool(out.get("complete") and out.get("closed"))
        kc["swept_in_import"] = True
    except Exception as exc:  # noqa: BLE001 - a committed import must never fail on its own epilogue
        log_failure(_LOG, "the counter sweep owed by this import did not run; they stay estimated", exc,
                    level=logging.WARNING)


def _drain_running() -> bool:
    """Whether the re-index drain's thread is running now. Never raises (an unreadable state answers False)."""
    try:
        from src.api.backup_v2 import _REINDEX_RESUME_JOB

        return bool(_REINDEX_RESUME_JOB._alive())
    except Exception:  # noqa: BLE001 - the report then keeps what the start said
        return False


def start_reindex_drain() -> tuple[bool, str | None]:
    """Start the background re-index drain. ``(started, detail)``; never raises.

    Its own function because there are now two callers: the per-import hand-off
    above, and the import QUEUE at the end of its exclusive window -- where it is the
    ONLY thing that starts the drain for a multi-item run, since every item's own
    hand-off correctly declined to.
    """
    try:
        from src.api.backup_v2 import _REINDEX_RESUME_JOB

        _REINDEX_RESUME_JOB.start()
        return True, None
    except Exception as exc:  # noqa: BLE001 - already-running is normal in a queue
        log_failure(_LOG, "re-index drain not started now; the backlog stays visible", exc, level=logging.INFO)
        return False, record_text(exc, typed=False)


def _stage_phase_name(stage_name: str) -> str:
    return _STAGE_TO_PHASE.get(stage_name, stage_name)


def _envelope_facts(envelope: dict | None) -> dict:
    """The completion panel's facts, lifted out of the signed backup envelope.

    Flat and small on purpose: this rides the status endpoint the UI polls once a
    second for hours, so it carries the numbers Q208 names and not the signature,
    the public key or the per-member list that would make a progress payload heavy
    for no reader.
    """
    manifest = (envelope or {}).get("manifest") or {}
    corpus = manifest.get("corpus") or {}
    tables = corpus.get("tables") or {}
    return {
        "app_version": manifest.get("app_version"),
        "backup_schema": manifest.get("backup_schema"),
        "alembic_rev": manifest.get("alembic_rev"),
        "encrypted": manifest.get("encrypted"),
        "tables": {str(k): int(v or 0) for k, v in tables.items()},
    }


class _Failure(NamedTuple):
    """A failed run, as the texts its handler made with the passphrases taken out (row 111): what is recorded after the handler has
    ended, so the failure itself (whose words can quote a passphrase) is never in flight while the journals write."""

    refused: bool
    cls: str
    msg: str
    traceback: str
    served: str


def _released_after(work: Callable[..., None], claimed: Any) -> Callable[..., None]:
    """``work`` that gives back the restore claim (row 619) when it ends, whichever way it ends."""

    def run(*args: Any, **kwargs: Any) -> None:
        try:
            work(*args, **kwargs)
        finally:
            claimed.release()

    return run


class VolumeBackupManager:
    """ONE volume backup OR restore at a time — you don't run two giant crypto+IO jobs
    concurrently. The destination directory is the durable artifact; a cancelled backup's
    partial volume set is removed so it can never be mistaken for a good backup."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state = "idle"  # idle|running|paused|cancelled|done|error
        self._mode = "backup"  # backup|restore|verify
        self._dest: str | None = None
        self._progress: dict[str, Any] = {}
        self._error: str | None = None
        self._summary: dict[str, Any] | None = None
        self._pause_requested = False
        #: Re-merge even an artifact already recorded as merged (set per start_restore).
        self._force = False
        #: Wall-clock start of the current/last job, so a reopened Export dialog can
        #: tell which of two managers' "done" states is the LATER export (J1).
        self._started_at: float | None = None
        #: The completed BACKUP summaries this process still holds, by resolved
        #: destination. The manager's own state is its LAST job, so a restore or a
        #: verify run after an export used to erase what that export measured, and a
        #: reopened panel then described a folder of encrypted volumes as holding no
        #: corpus (the 2026-09-26 click-through, J1). Small and bounded: the facts
        #: block is a table-count dict and a handful of numbers per export.
        self._done_backups: dict[str, dict[str, Any]] = {}

    def _alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _reap_or_reject(self, what: str = "") -> None:
        """Reject only a GENUINELY-running job; otherwise reap a finished worker so the
        next one can start. Call under ``self._lock``. ``what`` (``export``, ``import`` or
        ``verify``) names the start being refused, for the storage-events journal.

        Fixes the back-to-back race (field report 2026-07-02: "A volume backup/restore
        is already running" when importing several archives one after another): the
        worker sets its terminal state ("done") and returns, but ``_alive()`` stays True
        for the brief thread-teardown window — so a start fired the instant the poller
        saw "done" wrongly 409'd. Gate on the logical state instead, and join the
        lingering thread so exactly one worker ever runs. Sequential imports now hand
        off cleanly (parallel volume restores stay disallowed by design — one writer)."""
        if self._state == "running" and self._alive():
            storage_events.run_refused(what, "already-running", via="volume-set")
            raise RuntimeError("A volume backup/restore is already running.")
        if what in ("export", "import") and _rebuild_running():
            # R702: the rebuild switches the library file under every reader, so an export or a restore waits for it (the rebuild
            # refuses while one of these runs, and this is the other direction).
            storage_events.run_refused(what, "rebuild-running", via="volume-set")
            raise RuntimeError("The library is being rebuilt at the current settings; start this once the rebuild has finished.")
        if self._thread is not None:
            self._thread.join(timeout=5)  # instant once the work is done; a safety cap
            self._thread = None

    def _start_worker(self, thread: threading.Thread, claimed: Any = None) -> None:
        """Start the worker a start has just set the job to ``running`` for. Call under ``self._lock``.

        ``Thread.start()`` raises ``RuntimeError("can't start new thread")`` when the process or the machine is out of threads, and then
        no worker runs. Left alone that is a job that is running and never will be: every status read says ``running``, and the next
        start joins the thread that was never started (``_reap_or_reject``), which raises, so every later export, import and verify is
        refused until the process restarts. The job says ``error`` with the exception's CLASS (the
        text of an exception a start raises is not this manager's to repeat: a passphrase is in scope) and the error goes on.

        Only an ``Exception`` is taken (R393): an interrupt that lands while ``start()`` waits for the new thread to report in leaves the OS
        thread created and about to run the worker, and calling that job ``error`` would let a second start run a second worker beside it.
        STATED LIMIT: an interrupt before the OS thread exists leaves ``running`` with no worker, and the next start's join raises."""
        try:
            thread.start()
        except Exception as exc:
            if claimed is not None:
                claimed.release()  # row 619: no worker will give the restore claim back
            self._thread = None
            self._state = "error"
            self._error = f"{type(exc).__name__}: could not start the worker thread"
            raise

    def _on_prog(self, p: dict) -> None:
        with self._lock:
            self._progress = p
        # The run journal's view of progress. Deliberately AFTER the lock and
        # outside it: this fires once per merged article (~700k times on a large
        # import), and it is two attribute stores with no I/O -- see
        # runlog.RunLog.progress.
        runlog.progress(p)

    # -- backup ------------------------------------------------------------- #
    def start_backup(
        self,
        dest: str,
        passphrase: str,
        *,
        include_newsletters: bool = True,
        parity_fraction: float = 0.1,
        include_blobs: list[str] | None = None,
        verify_after_write: bool = True,
        _backup_fn: Callable[..., dict] | None = None,
        include_lanes: bool = False,
    ) -> dict:
        with self._lock, storage_events.run_refusals_net("export", via="volume-set", refused_as=storage_events.NOT_A_FOLDER):
            self._reap_or_reject("export")
            if not passphrase:
                storage_events.run_refused("export", "no-passphrase", via="volume-set")
                raise ValueError("the volume backup is always encrypted: a passphrase is required")
            destp = Path(dest)
            try:
                destp.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                storage_events.run_refused("export", "destination-unusable", failure=type(exc).__name__, via="volume-set")
                # the passphrase is in scope: scrubbed where the text is made, and the cause is not carried on
                reason = exception_text(exc, passphrase, typed=False)
                raise ValueError(sentence.said("Cannot use destination {destp}: {reason}", destp=destp, reason=sentence.judged(reason))) from None
            if not destp.is_dir():
                raise ValueError(sentence.said("{destp} is not a folder.", destp=destp))
            self._stop.clear()
            self._pause_requested = False
            self._state, self._mode, self._dest = "running", "backup", str(destp)
            self._error, self._summary = None, None
            self._started_at = time.time()
            self._progress = {"phase": "starting"}
            self._thread = threading.Thread(
                target=self._run_backup,
                args=(
                    destp,
                    passphrase,
                    include_newsletters,
                    parity_fraction,
                    include_blobs,
                    verify_after_write,
                    _backup_fn,
                    include_lanes,
                ),
                daemon=True,
                name="volume-backup",
            )
            self._start_worker(self._thread)
            return self.status()

    def _verify_after_write(self, destp, enabled: bool) -> dict:
        """Q218 = a: re-read every volume off the destination and check its checksum.

        Default ON, and the price is real -- a second full read of a set that may
        live on a slow removable drive. It buys the one failure class a write-side
        checksum cannot see: a stick that ACCEPTED every write and stored something
        else. The manifest is the reference, so this compares the bytes now on the
        drive against the bytes the export believed it wrote.

        FIVE OUTCOMES, kept apart on purpose, because "not verified" is not one fact:
        ``verified`` (every volume re-read and matched), ``failed`` (named volumes no
        longer match -- the backup is not to be trusted), ``off`` (the operator
        turned it off), ``stopped`` (the operator cancelled the re-read) and
        ``unavailable`` (the set could not be read back at all, e.g. a corpus-less
        export that wrote no volume manifest). A single boolean would let the last
        three read as the second, or worse, as the first.

        Row 1031 (R1025): ``verified`` needs the re-read to come from the DRIVE. Read through the system's page cache just
        after writing, it shows only the bytes this computer sent. Where every volume was read past the cache (Linux, macOS)
        a match is ``verified``; where it could not be (Windows, or a file system that refused) a match is ``reread``:
        "written and re-read", never "verified". A mismatch is ``failed`` either way.

        A cancelled verification NEVER cancels the backup: the volumes are written
        and the manifest is signed and swapped by the time this runs, so
        :class:`VolumeStopped` is caught HERE rather than allowed to reach the
        handler that deletes a partial set -- which would delete a complete one.
        """
        from src.backup.volumes import VolumeError, VolumeStopped, verify_volume_set

        if not enabled:
            return {
                "state": "off",
                "reason": "verify-after-write was turned off for this export",
                "method": None,
            }
        method = (
            "every volume re-read from the destination and its SHA-256 compared "
            "against the signed manifest (no decryption)"
        )
        cached_method = (
            "every volume re-read and its SHA-256 compared against the signed manifest (no decryption); this system could "
            "not read past its own cache, so the bytes compared may be the ones it sent rather than the ones the drive stored"
        )

        def _prog(p: dict) -> None:
            self._on_prog({**p, "phase": "verifying"})

        # The phase is announced BEFORE the first volume is hashed. verify_volume_set
        # reports after each volume, so on a slow drive the whole read of the first
        # (up to 600 MB) volume used to go on reading "Writing parity…" -- the one pass
        # that can double an export's time was never named on screen (J6).
        self._on_prog({"phase": "verifying", "volumes_verified": 0})
        try:
            res = verify_volume_set(destp, progress_cb=_prog, should_stop=self._stop.is_set, past_cache=True)
        except VolumeStopped:
            return {
                "state": "stopped",
                "reason": (
                    "the re-read was cancelled — the volumes were written, but they "
                    "were not read back"
                ),
                "method": method,
            }
        except (VolumeError, OSError) as exc:
            return {
                "state": "unavailable",
                "reason": f"the volume set could not be re-read: {exception_text(exc, typed=False)}",
                "method": method,
            }
        past = res.get("past_cache") is True
        state = ("verified" if past else "reread") if res.get("ok") else "failed"
        return {
            "state": state,
            "bad": list(res.get("bad") or []),
            "missing": list(res.get("missing") or []),
            "total": res.get("total"),
            "checked": res.get("checked"),
            "past_cache": past,
            "method": method if past else cached_method,
        }

    @held_during("passphrase")  # row 111: a third-party logger's record is scrubbed of it too
    def _run_backup(
        self,
        destp,
        passphrase,
        include_newsletters,
        parity_fraction,
        include_blobs,
        verify_after_write,
        backup_fn,
        include_lanes=False,
    ):
        from src.backup.volumes import VolumeStopped

        # The export "seems to work fine" (maintainer, 2026-07-31) -- which is
        # exactly why it is worth journalling: the numbers it has never left the
        # process, so nobody knows what "fine" costs, or where.
        runlog.begin(
            "export", label=destp.name, dest=str(destp),
            include_newsletters=include_newsletters, parity_fraction=parity_fraction,
            include_blobs=list(include_blobs or ()), include_lanes=bool(include_lanes),
        )
        # The storage-events journal keeps the last ten of these runs and writes this one OPEN, so a kill in the middle leaves "started,
        # never ended". The free bytes come after the open record: a stat that hangs on a dead mount leaves the run open, which is the fact.
        note = storage_events.run_started("export", via="volume-set")
        storage_events.run_free_space(note, "dest_free_bytes", destp)
        # Row 111: an outcome is recorded OUTSIDE the handler that caught it, from texts the handler scrubbed. The journals write to
        # the store, and an exception raised (or logged by a library, SQLAlchemy's pool among them) while a failure is being handled
        # carries that failure as its ``__context__``, whose text can quote the passphrase; out here none is in flight to chain to,
        # and the failure itself is not carried out of its handler.
        stopped = False
        failure: _Failure | None = None
        try:
            try:
                fn = backup_fn
                if fn is None:
                    from src.backup.artifact import write_volume_backup

                    fn = write_volume_backup
                summary = fn(
                    destp,
                    passphrase,
                    include_newsletters=include_newsletters,
                    parity_fraction=parity_fraction,
                    should_stop=self._stop.is_set,
                    progress_cb=self._on_prog,
                    include_blobs=include_blobs,
                    # Passed only when asked for, so an injected writer that predates R729 runs as before.
                    **({"include_lanes": True} if include_lanes else {}),
                )
                kept = {k: v for k, v in summary.items() if k != "envelope"}
                # The envelope itself stays out of the polled status (it carries the
                # signature and the public key, which a progress payload has no business
                # repeating) -- but the FACTS inside it are exactly what Q208's completion
                # panel lists, and throwing them away here is why the export used to end
                # in one line. Lifted into a small, flat block instead.
                kept["facts"] = _envelope_facts(summary.get("envelope"))
                kept["verify"] = self._verify_after_write(destp, verify_after_write)
                done_status = {"mode": "backup", "state": "done", "dest": str(destp), "summary": kept}
                with self._lock:
                    self._remember_backup(destp, kept)
                # BACKUP_SUMMARY.md, from the job and BEFORE "done" is published (J2): a
                # page that sees "done" and reads the folder must find the file already
                # there, and a page that was reloaded mid-export is not needed at all.
                from src.backup.export_summary import write_summary_for_export_job

                write_summary_for_export_job(destp, volume_status=done_status, run_note=note)
                with self._lock:
                    self._state = "done"
                    self._summary = kept
                    self._progress = {**self._progress, "phase": "done"}
                runlog.end(
                    "ok",
                    volumes=summary.get("volumes"),
                    bytes=summary.get("total_bytes") or summary.get("bytes"),
                    # The ENGINE's own wall_s, kept beside (never instead of) the
                    # journal's: they measure slightly different spans and both are real.
                    engine_wall_s=summary.get("wall_s"),
                    gate_held_s=summary.get("gate_held_s"),
                )
                storage_events.run_ended(
                    note,
                    "ok",
                    volumes=summary.get("volumes"),
                    bytes=summary.get("total_bytes") or summary.get("bytes"),
                    engine_wall_s=summary.get("wall_s"),
                    gate_held_s=summary.get("gate_held_s"),
                    snapshot_s=summary.get("snapshot_s"),
                    snapshot_bytes=summary.get("snapshot_bytes"),
                    verify=kept["verify"].get("state"),
                )
            except VolumeStopped:
                stopped = True
            except NewsletterFilterRefused as refused:
                # A stopped newsletter-free backup is served as it is: its text is one of two fixed
                # sentences whose only slot holds this module's own text or a class name, and the page
                # matches it whole (a passphrase that is a word in it would otherwise redact the match).
                # The log and the journal are written as for any failure below.
                log_failure(_LOG, "volume backup failed", refused, passphrase)
                failure = _Failure(
                    True,
                    type(refused).__name__,
                    record_text(refused, passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP),
                    record_traceback(refused, passphrase)[-runlog.FAILURE_TRACEBACK_KEEP :],
                    refused.served_text,
                )
            except Exception as exc:  # noqa: BLE001 - surface the failure, never crash the thread
                # The passphrase is in scope: what the exception says is scrubbed where it is made, for the log, the
                # journal and the status an endpoint serves (the cut comes after the scrub, never before it).
                log_failure(_LOG, "volume backup failed", exc, passphrase)
                said = record_text(exc, passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP)
                failure = _Failure(
                    False, type(exc).__name__, said, record_traceback(exc, passphrase)[-runlog.FAILURE_TRACEBACK_KEEP :], said
                )
            if stopped:
                with self._lock:
                    paused = self._pause_requested
                if paused:
                    # PAUSE keeps the finished volumes + the resume log: starting the
                    # backup again continues from them (the engine re-verifies every
                    # slice, so a resumed set is still one consistent snapshot). The
                    # partial set has NO final manifest, so it can never be mistaken
                    # for a good backup meanwhile.
                    with self._lock:
                        self._state = "paused"
                    runlog.end("paused")
                    storage_events.run_ended(note, "paused")
                else:
                    # END AFTER the cleanup, not before: deleting the partial set is
                    # part of this run, it touches the destination drive, and it is
                    # exactly the step an operator would want timed if a cancel ever
                    # appears to hang.
                    runlog.milestone("stage_begin", name="cleanup_partial")
                    self._cleanup_partial(destp)
                    runlog.milestone("stage_end", name="cleanup_partial")
                    with self._lock:
                        self._state = "cancelled"
                    runlog.end("cancelled")
                    storage_events.run_ended(note, "cancelled")
            elif failure is not None:
                # Recorded OUTSIDE the handler, from texts already scrubbed (row 111); the journal names a refusal as such.
                runlog.milestone("error", cls=failure.cls, msg=failure.msg, traceback=failure.traceback)
                runlog.end("error", cls=failure.cls)
                storage_events.run_ended(note, "refused" if failure.refused else "error", failure=failure.cls)
                with self._lock:
                    self._state, self._error = "error", failure.served
        finally:
            # The same net as the restore path: a no-op whenever an outcome was
            # recorded, and honest about its own ignorance when one was not.
            runlog.end("ended-without-a-recorded-outcome")
            storage_events.run_ended(note, "ended-without-a-recorded-outcome")

    # -- restore ------------------------------------------------------------ #
    def start_restore(
        self,
        src: str,
        passphrase: str,
        *,
        allow_unverified: bool = False,
        corpus_passphrase: str | None = None,
        force: bool = False,
        working_copy: Path | None = None,
        hold_after_merge: bool = False,
        final_activation: bool = True,
        already_merged_digests: Collection[str] = (),
        trust_fetch_history: bool | None = None,
        place_hf_models: bool = False,
        sample_checked_carry: bool = False,
        prestaged: Any = None,
        _restore_fn: Callable[..., dict] | None = None,
    ) -> dict:
        """Restore one artifact folder as a background job.

        ``prestaged`` is this folder's staged artifact when the import queue already staged it under the previous
        item's merge (row 422 P1): the restore takes it in place of its own reassembly, and every check before and
        after the staging runs as it would. The job owns it from here and removes it on every path, used or not.

        ``working_copy`` / ``hold_after_merge`` / ``already_merged_digests`` are the
        CHECKPOINT-GROUP seam (2026-09-07, the 2026-08-08 queue entry's item (b)).
        They are the queue's, not this manager's: the manager stays one-job-at-a-time
        by design and nothing here runs concurrently — the group is simply a working
        copy the queue hands to consecutive items instead of re-copying the whole
        corpus for each of them. Defaults reproduce the single-artifact behaviour
        exactly.

        ``already_merged_digests`` closes the one regression a carried working copy
        would otherwise introduce: :func:`find_completed_import` reads the LIVE
        corpus, which does not yet contain the group's earlier merges, so the same
        artifact queued twice inside one group would be merged twice. The queue knows
        what it has put in the copy and says so.
        """
        with self._lock, storage_events.run_refusals_net("import", via="volume-set", refused_as=storage_events.NOT_A_FOLDER):
            self._reap_or_reject("import")
            srcp = Path(src)
            if not srcp.is_dir():
                raise ValueError(sentence.said("{srcp} is not a folder to restore from.", srcp=srcp))
            # Row 619: the worker's arguments that can raise are built BEFORE the claim, so nothing between it and
            # ``_start_worker`` can leave it held.
            working = Path(working_copy) if working_copy is not None else None
            merged_digests = frozenset(already_merged_digests or ())
            # Row 619 (R907): one restore at a time per data folder, across processes; the import queue's own items run under
            # the queue's claim. Taken after every check that can refuse and before the job reads as running; the worker gives
            # it back when it ends, and ``_start_worker`` does when no worker starts.
            from src.backup import restore_claim

            try:
                claimed: restore_claim.Claim | None = restore_claim.claim("volume-set")
            except restore_claim.RestoreBusy:
                claimed = None  # a fresh refusal is raised below: nothing caught here is raised again as it is
            if claimed is None:
                storage_events.run_refused("import", "restore-running", via="volume-set")
                raise restore_claim.RestoreBusy()
            # Re-merge an artifact this corpus has already merged. Additive and
            # off by default: the skip exists because the redundant work is
            # expensive, not because re-merging is unsafe -- the merge is
            # idempotent, so forcing costs time and nothing else.
            self._force = bool(force)
            self._stop.clear()
            self._pause_requested = False
            self._state, self._mode, self._dest = "running", "restore", str(srcp)
            self._error, self._summary = None, None
            self._started_at = time.time()
            # phase 1 of the restore's user-visible sequence (the total is filled in
            # by _run_restore, which knows run_restore's own plan for these flags).
            self._progress = {
                "phase": "verifying",
                "phase_index": _RESTORE_MANAGER_PHASES.index("verifying") + 1,
            }
            self._thread = threading.Thread(
                target=_released_after(self._run_restore, claimed),
                args=(srcp, passphrase, allow_unverified, corpus_passphrase, _restore_fn),
                kwargs={
                    "working_copy": working,
                    "hold_after_merge": bool(hold_after_merge),
                    # R7a: False when another item of the same group will merge
                    # after this one, so this activation is an intermediate
                    # checkpoint and may take the scoped file check.
                    "final_activation": bool(final_activation),
                    "already_merged_digests": merged_digests,
                    # The Q701-note per-import answer. None = "this import did not
                    # choose", which run_restore resolves to the operator's stored
                    # first-launch answer -- so a caller that sends nothing keeps
                    # today's behaviour exactly.
                    "trust_fetch_history": trust_fetch_history,
                    # R787: Hugging Face models the artifact carries are placed only when the person
                    # ticked them, with the target folder shown; False (every caller that does not
                    # ask) leaves them in the artifact, counted.
                    "place_hf_models": place_hf_models is True,
                    # Row 1085 (R1041): opt-in per import, only an explicit True.
                    "sample_checked_carry": sample_checked_carry is True,
                    "prestaged": prestaged,
                },
                daemon=True,
                name="volume-restore",
            )
            self._start_worker(self._thread, claimed)
            return self.status()

    @restore_marker.marked  # R712: an export refuses to start or resume while this runs
    @held_during("passphrase", "corpus_passphrase")  # row 111
    def _run_restore(
        self,
        srcp,
        passphrase,
        allow_unverified,
        corpus_passphrase,
        restore_fn,
        *,
        trust_fetch_history: bool | None = None,
        place_hf_models: bool = False,
        sample_checked_carry: bool = False,
        working_copy: Path | None = None,
        hold_after_merge: bool = False,
        final_activation: bool = True,
        already_merged_digests: frozenset[str] = frozenset(),
        prestaged: Any = None,
    ):
        from src.backup.merge import (
            HalfMigratedStoreRefused,
            RestoreAborted,
            RestoreRefused,
            WriterJobsRefused,
        )
        from src.backup.volumes import VolumeStopped

        # ONE run journal per queue item, opened before anything expensive. Eight
        # sequential imports at ~10 h each sharing one run_id would wrap the beat
        # ring and lose the early hours of every item but the last.
        _rl = runlog.begin("import", label=srcp.name, dest=str(srcp), force=self._force)
        # Row 824: the journal's id travels in the summary, so a queue that later discards this item's checkpoint group can
        # say so in this run's journal (``runlog.mark_discarded``); absent when the journal is off or refused.
        _journal = {"journal_run_id": _rl.run_id} if _rl is not None else {}
        # Written OPEN to the storage-events journal (a kill in the middle leaves "started, never ended"); see _run_backup.
        note = storage_events.run_started("import", via="volume-set")
        # Row 422 P1: a staging handed in by the queue is this job's from here; it is removed below unless the restore
        # took it, which then removes it as it removes its own.
        prestaged_taken = [False]
        try:
            if restore_fn is not None:
                summary = restore_fn(srcp, passphrase)
                with self._lock:
                    self._state, self._summary = "done", summary
                    self._progress = {"phase": "done"}
                runlog.end("ok", injected_restore_fn=True)
                storage_events.run_ended(note, "ok")
                return
            from src.backup.artifact import cleanup_staging, read_volume_backup
            from src.backup.merge import (
                artifact_source_digest,
                find_completed_import,
                import_cache_mb,
                import_reindex_commit_batch,
                restore_stage_plan,
                run_restore,
            )

            # ALREADY MERGED? Answered from one small JSON read, BEFORE verify,
            # parity-recovery, reassembly and staging -- which is the only place
            # the question is worth asking. Field logs 2026-07-31: 8 of 18 imports
            # added ZERO articles, the largest spending 2.96 h to merge 700,503
            # duplicates and leave the corpus byte-identical.
            #
            # Deliberately NOT silent (an import that quietly does nothing is
            # indistinguishable from one that failed): the skip names the batch and
            # date it matched, and `force` re-imports regardless.
            _digest = artifact_source_digest(srcp)
            _already = None if self._force else find_completed_import(_digest)
            # ...and the same question against the OPEN CHECKPOINT GROUP, which the
            # live corpus cannot answer yet: an artifact already merged into the
            # working copy this item is about to be handed is just as merged, it is
            # simply not durable yet. Without this the skip would silently stop
            # working the moment K > 1, for exactly the duplicate-artifact case the
            # field log says is 8 of 18 imports.
            if (
                _already is None
                and not self._force
                and _digest
                and _digest in already_merged_digests
            ):
                _already = {
                    "batch_id": None,
                    "imported_at": None,
                    "in_open_checkpoint_group": True,
                }
            if _already is not None and not _already.get("in_open_checkpoint_group"):
                # R729: an artifact whose living sources did not merge last time is run again
                # (its corpus merge is a no-op), so its lanes are never left behind for good.
                from src.backup.lane_merge import lanes_pending

                if lanes_pending(_digest):
                    _LOG.info("importing %s again: its living sources are still owed", srcp)
                    _already = None
            if _already is not None:
                summary = {
                    "skipped": "already-merged",
                    "source_digest": _digest,
                    "merged_as_batch": _already["batch_id"],
                    "merged_at": _already["imported_at"],
                    # Which of the two answers this was. "Already in your corpus" and
                    # "already in this run's uncommitted working copy" are different
                    # facts, and only the first survives a kill -- so a reader who is
                    # deciding whether to re-run needs to see which one they got.
                    "in_open_checkpoint_group": bool(
                        _already.get("in_open_checkpoint_group")
                    ),
                    "note": (
                        "this exact artifact was already merged; nothing to do. "
                        "Re-import with force to merge it again."
                    ),
                    **_journal,
                }
                _LOG.info(
                    "skipping %s: already merged as batch %s on %s",
                    srcp, _already["batch_id"], _already["imported_at"],
                )
                with self._lock:
                    self._state, self._summary = "done", summary
                    self._progress = {"phase": "skipped-already-merged"}
                runlog.end(
                    "skipped-already-merged",
                    merged_as_batch=_already["batch_id"], merged_at=_already["imported_at"],
                )
                storage_events.run_settleable(note, _journal.get("journal_run_id"))  # row 824: a later discard can say so
                storage_events.run_ended(note, "skipped-already-merged")
                return

            # Where the restore stages (the data folder) and so what a full drive would stop; read after the skip above, which writes nothing.
            storage_events.run_free_space(note, "data_free_bytes")

            # The memory an ENCRYPTED corpus's merge needs, asked before the hours of reassembly and
            # staging rather than after them (the merge's own check stays, with the exact figure).
            from src.backup.merge import check_memory_before_staging

            check_memory_before_staging()

            # "Import owns the machine" (field-feedback Session A §4, ruled):
            # a large volume restore competes for the single-writer gate and
            # CPU with any in-flight background collection pass, so
            # collection is paused for the restore's WHOLE duration
            # (reassemble + merge + re-index) and resumed afterward. A
            # THROUGHPUT courtesy, never a correctness requirement -- a
            # pause/resume hiccup must never abort or corrupt an otherwise-
            # good restore, so both sides are best-effort. What the pause
            # is: the collection loop and "Run now" (merge.py then waits,
            # bounded, for a pass in flight before it copies). What it is
            # not: the housekeeping lane, the Wikipedia drain, background
            # jobs, AI sweeps, boot upkeep and the API write routes keep
            # running, and what they commit between the copy and the swap is
            # discarded by the swap (see the ``exclusive`` note in merge.py).
            from src.scheduler.runner import (
                owns_the_machine,
                pause_for_exclusive_operation,
                resume_after_exclusive_operation,
            )

            # The user-visible phase TOTAL for this restore: our own manager phases
            # plus run_restore's own plan for these exact flags. Computed, never a
            # constant -- run_restore's plan legitimately differs by commit /
            # reindex_imported (field ruling 2026-07-29 item 17).
            _restore_plan = restore_stage_plan(
                commit=True,
                reindex_imported=not defer_reindex(),
                hold_after_merge=hold_after_merge,
            )
            _phase_total = len(_RESTORE_MANAGER_PHASES) + len(_restore_plan)

            def _phase_of(stage_name: str) -> int:
                """Visible phase index of one run_restore stage. 0 means "not in this
                restore's plan" -- an honest unknown, never a guessed position."""
                if stage_name not in _restore_plan:
                    return 0
                return len(_RESTORE_MANAGER_PHASES) + _restore_plan.index(stage_name) + 1

            # The claim is taken LAST, right before the ``try`` whose ``finally`` gives it back (R383, security read of B3 delta 3): the hold
            # is counted, so a claim stranded by a raise in between would keep collection off until the app restarts.
            was_paused = False
            # R383: the claim this restore takes on the scheduler's hold, so its resume releases exactly that one (the hold is counted)
            hold_claim: list[bool] = []
            try:
                was_paused = pause_for_exclusive_operation(claim=hold_claim)
            except Exception as exc:  # noqa: BLE001 - the pause is a courtesy, never load-bearing
                log_failure(
                    _LOG,
                    "pausing background collection for the restore failed",
                    exc,
                    passphrase,
                    corpus_passphrase,
                    level=logging.WARNING,
                )

            try:
                self._on_prog({
                    "phase": "reassembling", "own_the_machine": True,
                    "phase_index": _RESTORE_MANAGER_PHASES.index("reassembling") + 1,
                    "phase_total": _phase_total,
                })
                from src.backup.merge import (
                    refuse_half_migrated_store,
                    refuse_while_writer_jobs_run,
                )

                # Before the verify and reassembly, so a refusal costs no staging: a corpus a country migration left half done (R788,
                # row 325) first, since the writer check stops the jobs it may stop and starts them again only when it refuses itself.
                refuse_half_migrated_store()
                # (R659) Row 1110: an item merging into a checkpoint group's carried copy never waits (the copy predates the wait).
                # A backup staged ahead (row 422) is on disk already: never kept through a wait either.
                refuse_while_writer_jobs_run(
                    may_wait=prestaged is None and not (working_copy is not None and Path(working_copy).exists())
                )
                if prestaged is not None:
                    # Staged under the previous item's merge by the same reader (row 422 P1): the same checks, earlier.
                    staged = prestaged
                else:
                    try:
                        staged = read_volume_backup(
                            srcp, passphrase, corpus_passphrase=corpus_passphrase,
                            should_stop=self._stop.is_set,
                        )  # verify + parity-recover + reassemble
                    except VolumeStopped:
                        # The Stop reached the staging between two volumes (the reader removed it): a cancellation.
                        raise RestoreAborted("the import was stopped while its backup was being staged") from None
                try:
                    if staged is prestaged:
                        # From here the cleanup below owns it (no call between the hand-over and its try).
                        prestaged_taken[0] = True
                        runlog.milestone("prestaged", stage_a=getattr(staged, "stage_a_timings", None) or {})
                    self._on_prog({
                        "phase": "merging", "own_the_machine": True,
                        "phase_total": _phase_total,
                    })

                    def _merge_prog(done: int, total: int, name: str) -> None:
                        # Report the merge step so the UI shows a determinate bar + a
                        # rule-of-three ETA over the "Merging (additive)…" phase.
                        self._on_prog(
                            {
                                "phase": "merging",
                                "merge_step": done,
                                "merge_steps": total,
                                "merge_label": name,
                                "own_the_machine": True,
                                # Carry the position through the fine-grained pings
                                # too: without it the "phase N of M" counter would
                                # blank out for the whole of the two LONGEST phases,
                                # which are exactly the ones a user is waiting on.
                                "phase_index": _phase_of("merge"),
                                "phase_total": _phase_total,
                            }
                        )
                        # durable=False: this fires from inside merge_corpus's
                        # single BEGIN IMMEDIATE, which holds the process-wide
                        # write gate. Fourteen fsyncs there are bounded and
                        # negligible against hours of work -- but on the failing
                        # or full disk this journal exists to diagnose, an fsync
                        # can block for seconds while the gate is held, and every
                        # other writer would feel it. The next milestone's fsync
                        # flushes these to the platter anyway.
                        runlog.milestone(
                            "merge_step", durable=False, step=done, steps=total, label=name
                        )

                    def _reindex_prog(done: int, total: int) -> None:
                        # A DISTINCT "reindexing" phase (2026-07-19 field report): the
                        # post-merge per-article re-index used to run silently after the
                        # 14-step merge finished, leaving the UI frozen on "14/14" for
                        # however long the (previously single-core, unbatched) CPU-bound
                        # extraction took -- sometimes hours on a large restore, reading
                        # as a hang. Now reported as its own phase with real done/total.
                        self._on_prog({
                            "phase": "reindexing", "reindex_done": done,
                            "reindex_total": total, "own_the_machine": True,
                            "phase_index": _phase_of("reindex"),
                            "phase_total": _phase_total,
                        })

                    from src.analytics.reindex_parallel import all_cores_worker_count

                    def _stage_prog(name: str) -> None:
                        # A coarse "now doing: X" ping for stages B/D/E/G, which have
                        # no callback of their own (§4 item 2), carrying its POSITION
                        # so the UI can say "phase 11 of 19" instead of leaving the
                        # user with no sense of how much remains (field ruling
                        # 2026-07-29 item 17). The position is derived HERE from
                        # run_restore's own published plan rather than being pushed
                        # through stage_progress_cb: widening that callback's contract
                        # would silently starve any caller still passing a 1-argument
                        # sink, because StageTimings swallows the resulting TypeError.
                        self._on_prog({
                            "phase": _stage_phase_name(name),
                            "own_the_machine": True,
                            "phase_index": _phase_of(name),
                            "phase_total": _phase_total,
                        })

                    # Own-the-machine only when the pause ACTUALLY confirmed a
                    # running pass was there and got signalled to stop (§4 item 3) --
                    # a concurrency-skeptic MEDIUM finding (2026-07-24): these were
                    # applied unconditionally regardless of was_paused, so if
                    # pause_for_exclusive_operation() had raised (was_paused stays
                    # False, the scheduler's real state then unknown), the restore
                    # would STILL grab all cores + an enlarged cache while a pass
                    # might genuinely still be running -- contradicting the code's
                    # own stated precondition. was_paused == False also covers the
                    # harmless case (nothing was running to begin with); falling
                    # back to None (each parameter's own pre-existing, conservative
                    # default: worker_count()'s auto-detect / no PRAGMA at all)
                    # there costs a little throughput, never correctness -- the
                    # safe direction to err.
                    # ``reindex_commit_batch`` (field report 2026-07-29) was the one
                    # own-the-machine knob this call site never passed, so the restore's
                    # re-index silently fell back to OO_REINDEX_COMMIT_BATCH's default of
                    # 1 -- one commit, hence one fsync through the SQLCipher codec, PER
                    # ARTICLE, for every merged article. Gated on was_paused exactly like
                    # its two siblings above: a wide batch holds the single-writer gate
                    # across the batch, which is free when collection is confirmed paused
                    # and rude when it is not.
                    # OWNERSHIP, not liveness (field report 2026-07-30). These were
                    # gated on `was_paused`, which answers "did I stop a running
                    # collection loop" -- False on a fresh install (nothing was
                    # running to stop) and False for every item of an import queue
                    # (the queue's own window already paused it). In BOTH cases the
                    # machine is owned MORE completely, and all three knobs silently
                    # reverted to their conservative defaults -- most damagingly
                    # OO_REINDEX_COMMIT_BATCH's 1, one commit per article. See
                    # runner.owns_the_machine for the full reasoning.
                    _owned = owns_the_machine()
                    _reindex_workers = all_cores_worker_count() if _owned else None
                    _merge_cache_mb = import_cache_mb() if _owned else None
                    _reindex_batch = import_reindex_commit_batch() if _owned else None

                    # The knobs this run ACTUALLY resolved, recorded before the
                    # work rather than in the final report -- a killed run's
                    # settings are half the diagnosis, and the final report is
                    # precisely what a killed run never writes.
                    runlog.milestone(
                        "knobs",
                        owns_the_machine=_owned,
                        was_paused=was_paused,
                        reindex_workers=_reindex_workers,
                        merge_cache_mb=_merge_cache_mb,
                        reindex_commit_batch=_reindex_batch,
                        exclusive=_owned,
                        phase_total=_phase_total,
                    )

                    report = run_restore(
                        staged,
                        commit=True,
                        allow_unverified=allow_unverified,
                        trust_fetch_history=trust_fetch_history,
                        sample_checked_carry=sample_checked_carry is True,
                        # Recorded WITH the merge, in its transaction, so the next
                        # import of these same bytes is answered in milliseconds
                        # instead of hours. None when unreadable -- an unknown
                        # never matches, so it costs a redundant import at worst.
                        source_digest=_digest,
                        progress_cb=_merge_prog,
                        reindex_progress_cb=_reindex_prog,
                        stage_progress_cb=_stage_prog,
                        reindex_imported=not defer_reindex(),
                        reindex_workers=_reindex_workers,
                        reindex_commit_batch=_reindex_batch,
                        merge_cache_mb=_merge_cache_mb,
                        # Ruling 2026-07-29 item 15: Stop is IMMEDIATE. Before the
                        # atomic swap this aborts with the live corpus untouched;
                        # after it, it stops the (resumable) re-index tail. This job
                        # used to ignore self._stop entirely on the restore path, so
                        # a Stop button during an import was inert.
                        should_stop=self._stop.is_set,
                        # Import-speed fix 2026-07-30: lets the two whole-corpus
                        # snapshots copy the corpus's bytes instead of re-encrypting it
                        # row by row through the codec. Gated on the SAME confirmed
                        # exclusivity as the three own-the-machine knobs above (or on
                        # the queue's window, when this restore is one item of a run):
                        # the fast path holds the write gate for the copy, which is free
                        # when collection is confirmed paused and rude when it is not.
                        exclusive=_owned,
                        # The checkpoint-group seam. Both are None/False for every
                        # caller but the queue running K > 1, so the single-artifact
                        # path is unchanged.
                        working_copy=working_copy,
                        hold_after_merge=hold_after_merge,
                        final_activation=final_activation,
                        # Row 422 P6: the drain this deferral starts (hand_off_reindex, or the queue's end) closes the
                        # counter sweep, so the commit leaves it there behind the durable R22 marker.
                        counters_left_to_drain=defer_reindex(),
                    )
                    from src.backup import own_net

                    own_net.note_restore_checked(report, stopped=self._stop.is_set())  # row 1497: a queue's item is the queue's to note
                    # S6.2: an artifact that CARRIES the large public files puts them
                    # back once the corpus merge has committed -- after, because a
                    # placement is not undone by the merge aborting, and a restore that
                    # failed should leave the machine as it found it. Best-effort by
                    # design: the corpus is the thing that must not be lost, and a
                    # wiki dump that did not land is re-downloadable. It is REPORTED
                    # either way, because a silent partial placement is the failure the
                    # folder restore's own caveat exists to prevent.
                    if staged.file_members:
                        from src.backup.folder_backup import place_artifact_file_members

                        try:
                            report["file_members"] = place_artifact_file_members(
                                staged.staging_dir,
                                staged.file_members,
                                should_stop=self._stop.is_set,
                                place_hf=place_hf_models,
                            )
                        except Exception as exc:  # noqa: BLE001 - never lose a good merge
                            log_failure(
                                _LOG,
                                "placing the artifact's large files failed",
                                exc,
                                passphrase,
                                corpus_passphrase,
                                level=logging.WARNING,
                            )
                            report["file_members"] = {
                                "placed": 0,
                                "error": record_text(exc, passphrase, corpus_passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP),
                                "method": (
                                    "The corpus restored; putting the large public files "
                                    "back did not. They are re-downloadable, and the "
                                    "artifact still carries them."
                                ),
                            }
                    # R729: the living-source stores the artifact carries, merged once the
                    # corpus has, each in its own transaction. Never costs the corpus merge: a
                    # lane that fails is left as it was and reported. A lane-less backup has no
                    # members here and this adds nothing to the report.
                    lane_members = getattr(staged, "lane_members", None)
                    held_lanes: dict[str, Any] | None = None
                    if lane_members:
                        from src.backup.lane_merge import (
                            deferred_report,
                            hold_lane_members,
                            mark_lanes_owed,
                            merge_staged_lanes,
                            record_lane_outcome,
                        )
                        from src.database.connect import get_passphrase

                        try:
                            if not report.get("held"):
                                # Owed from here until the outcome says otherwise: a kill
                                # mid-merge must not let the next import skip this backup.
                                mark_lanes_owed(_digest, lane_members)
                            if report.get("held"):
                                # The corpus sits on the queue's working copy until its group
                                # commits; lanes written now would outlive a group that fails.
                                # Their (still encrypted) members wait beside that copy, and
                                # the queue merges them when the group commits.
                                report["living_sources"] = deferred_report(lane_members)
                                if working_copy is not None:
                                    held_lanes = hold_lane_members(
                                        staged.staging_dir, lane_members, Path(working_copy).parent, _digest
                                    )
                            else:
                                report["living_sources"] = merge_staged_lanes(
                                    staged.staging_dir,
                                    lane_members,
                                    [corpus_passphrase, get_passphrase(), passphrase],
                                )
                        except Exception as exc:  # noqa: BLE001 - the corpus already committed; never report it as failed
                            log_failure(_LOG, "merging the living sources failed", exc, passphrase, corpus_passphrase, level=logging.WARNING)
                            report["living_sources"] = {
                                "lanes": [],
                                "error": record_text(exc, passphrase, corpus_passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP),
                                "method": "The corpus restored; merging the living sources did not, and they are unchanged.",
                            }
                        record_lane_outcome(_digest, report["living_sources"])
                        # The restore persisted its report before the lanes merged: add the
                        # lanes' outcome to it (additive; never a figure the restore measured).
                        if report.get("persisted_report_path"):
                            try:
                                from src.backup.import_reports import annotate_import_report

                                annotate_import_report(
                                    Path(report["persisted_report_path"]),
                                    {"living_sources": report["living_sources"]},
                                    secrets=(passphrase, corpus_passphrase),
                                )
                            except Exception as exc:  # noqa: BLE001 - the report is an aid; the merge stands
                                log_failure(_LOG, "adding the living sources to the import report failed", exc, passphrase, corpus_passphrase, level=logging.WARNING)
                    with self._lock:
                        self._state, self._summary = "done", {
                            "report": report,
                            # The queue needs BOTH to drive its group: the digest so
                            # a later item in the same group is answered from the
                            # working copy, and held-ness so it knows whether this
                            # item is durable or is riding on a copy that a kill
                            # would discard.
                            "source_digest": _digest,
                            "held": bool(report.get("held")),
                            # R729: where a held item's lane members wait for the group's commit.
                            **({"held_lanes": held_lanes} if held_lanes else {}),
                            **_journal,
                        }
                        self._progress = {"phase": "done"}
                    # A HELD item has no corpus to read a backlog from -- its
                    # articles are in the working copy, not the live store, so
                    # handing off there would report the PREVIOUS state as this
                    # item's and start a drain over articles that are not there. The
                    # checkpoint that commits the group hands off for all of them.
                    # Scoped to `held` deliberately: every other outcome reaches this
                    # line exactly as it did before.
                    # A sweep left to the drain is handed off whatever the switch reads now (row 422 P6).
                    if (defer_reindex() or (report.get("keyword_counters") or {}).get("left_to_drain")) and not report.get("held"):
                        hand_off_reindex(report)
                    # R787 reads: the large files' outcome in counts, so the journal never records a clean
                    # success the screen calls incomplete.
                    _fm_raw = report.get("file_members")
                    _fm: dict = _fm_raw if isinstance(_fm_raw, dict) else {}
                    runlog.end("ok", **{
                        k: report.get(k) for k in ("batch_id", "reindexed", "articles_merged")
                        if report.get(k) is not None
                    }, **{
                        f"files_{k}": _fm[k] for k in ("placed", "skipped", "refused_total", "missing_total", "hf_not_chosen")
                        if isinstance(_fm.get(k), int)
                    }, **({"files_incomplete": True} if _fm.get("incomplete") or _fm.get("error") else {}))
                    if report.get("held"):
                        storage_events.run_settleable(note, _journal.get("journal_run_id"))  # row 824: a later discard can say so
                    storage_events.run_ended(
                        note, "ok", articles_merged=report.get("articles_merged"), reindexed=report.get("reindexed")
                    )
                finally:
                    cleanup_staging(staged)
            finally:
                from src.backup.merge import start_jobs_stopped_for_restore

                # The jobs this restore stopped (R659), whatever its outcome; never raises. The ones it paused (row 1110) start below,
                # once its own hold is released.
                start_jobs_stopped_for_restore(resume_paused=False)
                try:
                    try:
                        resume_after_exclusive_operation(was_paused, claim=hold_claim)
                    except Exception as exc:  # noqa: BLE001 - the resume is a courtesy, never load-bearing
                        log_failure(
                            _LOG,
                            "resuming background collection after the restore failed",
                            exc,
                            passphrase,
                            corpus_passphrase,
                            level=logging.WARNING,
                        )
                finally:
                    # Row 1110: the jobs this restore paused start again once its hold is released, whatever the release did (not
                    # inside an import run: that run's pause has an owner, which this leaves alone). Never raises.
                    from src.jobs.background import resume_jobs_after_import

                    resume_jobs_after_import()
        except RestoreRefused as exc:
            # NOT the operator: a swap barrier refused because another job still held
            # the corpus. Same disposable-staging, byte-identical-live-corpus outcome
            # as a Stop -- which is why it subclasses RestoreAborted and must be caught
            # BEFORE it -- but a different ACTOR, so it gets MergeError's treatment: a
            # well-formed refusal the user must read, carrying its own honest message.
            #
            # Two things were wrong with reporting it as `cancelled`. It sent an
            # operator who cancelled nothing looking for a job they never started; and
            # the cancelled branch below clears `_error`, while the SPA rejects a
            # cancelled state with `s.error || view.text || state` -- so the one
            # actionable sentence ("another job is still writing to your corpus (...)",
            # naming the holder) was dropped on the way to the UI and the operator got
            # a bare "cancelled".
            said = record_text(exc, passphrase, corpus_passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP)
            _LOG.warning("volume restore refused before the swap: %s", said)
            runlog.end("refused", detail=said)  # already cut to FAILURE_MSG_KEEP above: one bound, not two
            # Three refusals reach here: the swap barrier's (another job still held the corpus), R659's (a registered job is writing to
            # it, raised before anything was staged) and R788's (a country migration left the corpus half done, row 325). The journal names
            # which, so a reader of the record is not sent after a lease holder.
            if issubclass(type(exc), WriterJobsRefused):
                storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="writer-jobs")
            elif issubclass(type(exc), HalfMigratedStoreRefused):
                storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="half-migrated")
            else:
                storage_events.run_ended(note, "refused", failure=type(exc).__name__, reason="barrier")
            with self._lock:
                self._state = "error"
                self._error = said
                self._progress = {"phase": "refused", "detail": said}
        except RestoreAborted as exc:
            # The operator's own Stop, honoured before the swap -- a normal outcome,
            # never an error. The live corpus is byte-identical; the staging dir is
            # cleaned by the finally above.
            said = record_text(exc, passphrase, corpus_passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP)
            _LOG.info("volume restore stopped by the operator: %s", said)
            runlog.end("stopped-by-operator", detail=said)  # already cut to FAILURE_MSG_KEEP above: one bound, not two
            storage_events.run_ended(note, "stopped-by-operator", failure=type(exc).__name__)
            with self._lock:
                self._state = "cancelled"
                self._error = None
                self._progress = {"phase": "cancelled", "detail": said}
        except Exception as exc:  # noqa: BLE001
            # The passphrases are in scope (the corpus's too): every text below is scrubbed where it is made.
            log_failure(_LOG, "volume restore failed", exc, passphrase, corpus_passphrase)
            from src.backup.merge import restore_failure_text

            # A MergeError is an intentional, well-formed refusal (the live DB stays
            # untouched) -- its own message is already the honest detail. Anything
            # else (e.g. a genuine UNIQUE-constraint data conflict) gets the same
            # classification the single-shot /api/backup/legacy/restore endpoint applies
            # (P0-2, _restore_error) -- this job used to store the bare str(exc)
            # instead, so a data-merge conflict read as an unqualified, unhelpful
            # "UNIQUE constraint failed:" in the UI (field bug 2026-07-15).
            detail = restore_failure_text("restore", exc, passphrase, corpus_passphrase)
            # The traceback, bounded and scrubbed. `cls` + `msg` alone lose the
            # single most useful artefact a failed run leaves behind. The detail the job serves is cut AFTER its scrub.
            detail = detail[: runlog.FAILURE_MSG_KEEP]
            runlog.milestone(
                "error",
                cls=type(exc).__name__,
                msg=record_text(exc, passphrase, corpus_passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP),
                traceback=record_traceback(exc, passphrase, corpus_passphrase)[-runlog.FAILURE_TRACEBACK_KEEP :],
            )
            runlog.end("error", cls=type(exc).__name__)
            storage_events.run_ended(note, "error", failure=type(exc).__name__)
            with self._lock:
                self._state, self._error = "error", detail
        finally:
            if prestaged is not None and not prestaged_taken[0]:
                # Skipped as already merged, refused before staging, or stopped: the staging handed in goes now.
                from src.backup.artifact import cleanup_staging as _cleanup_prestaged

                _cleanup_prestaged(prestaged)
            # A net for an exit path not enumerated above. A no-op whenever an
            # outcome WAS recorded (the ambient run is already cleared), so it can
            # never overwrite a real one -- and it names its own ignorance rather
            # than guessing "ok".
            runlog.end("ended-without-a-recorded-outcome")
            storage_events.run_ended(note, "ended-without-a-recorded-outcome")

    # -- verify -------------------------------------------------------------- #
    def start_verify(
        self,
        src: str,
        passphrase: str | None = None,
        *,
        _verify_fn: Callable[..., dict] | None = None,
    ) -> dict:
        """Run the end-to-end volume-set verification as a background job (a 100 GB
        set is a full read — never on the request thread). Without a passphrase:
        signature + every checksum; with it: every volume is also stream-decrypted
        into a hash sink. The report lands in ``summary``."""
        with self._lock, storage_events.run_refusals_net("verify", via="volume-set", refused_as=storage_events.NOT_A_FOLDER):
            self._reap_or_reject("verify")
            srcp = Path(src)
            if not srcp.is_dir():
                raise ValueError(sentence.said("{srcp} is not a folder to verify.", srcp=srcp))
            self._stop.clear()
            self._pause_requested = False
            self._state, self._mode, self._dest = "running", "verify", str(srcp)
            self._error, self._summary = None, None
            self._started_at = time.time()
            self._progress = {"phase": "verifying"}
            self._thread = threading.Thread(
                target=self._run_verify,
                args=(srcp, passphrase, _verify_fn),
                daemon=True,
                name="volume-verify",
            )
            self._start_worker(self._thread)
            return self.status()

    @held_during("passphrase")  # row 111
    def _run_verify(self, srcp, passphrase, verify_fn):
        note = storage_events.run_started("verify", via="volume-set")  # written open; see _run_backup
        failure: _Failure | None = None
        try:
            try:
                fn = verify_fn
                if fn is None:
                    from src.backup.stream_backup import verify_stream_backup

                    fn = verify_stream_backup
                report = fn(srcp, passphrase)
                with self._lock:
                    self._state = "done"
                    self._summary = {"report": report}
                    self._progress = {"phase": "done"}
                # The run finished; whether the SET passed is its own fact (a verification that found a bad set is not a failed run).
                storage_events.run_ended(note, "ok", set_ok=report.get("ok") if isinstance(report, dict) else None)
            except Exception as exc:  # noqa: BLE001 - surface the failure, never crash the thread
                log_failure(_LOG, "volume verify failed", exc, passphrase)
                failure = _Failure(False, type(exc).__name__, "", "", record_text(exc, passphrase, typed=False, limit=runlog.FAILURE_MSG_KEEP))
            if failure is not None:
                # Recorded OUTSIDE the handler (row 111, as in _run_backup): nothing written here can chain the failure.
                storage_events.run_ended(note, "error", failure=failure.cls)
                with self._lock:
                    self._state, self._error = "error", failure.served
        finally:
            storage_events.run_ended(note, "ended-without-a-recorded-outcome")  # a no-op once an outcome was written

    # -- controls ----------------------------------------------------------- #
    def cancel(self) -> None:
        """Stop a running backup OR restore.

        A BACKUP stops between volumes and its partial set is CLEANED, so it can
        never be mistaken for a good backup.

        A RESTORE (2026-07-29, ruling item 15 -- this path used to ignore the stop
        entirely) stops at the next boundary in reassembly, the 14 merge steps, or
        a pre-swap stage: all of those run on a disposable staging dir and a working
        copy, so the abort is FREE and COMPLETE and the live corpus is byte-identical.
        The atomic swap itself is uninterruptible by design (there is no sound undo
        for it), so a stop arriving after it stops only the remaining post-swap work
        -- the re-index, whose durable cursor resumes it later. The UI must state
        which of the two happened rather than implying an undo that does not exist."""
        with self._lock:
            self._pause_requested = False
        self._stop.set()

    def pause(self) -> None:
        """Stop a running backup (between volumes) KEEPING the finished volumes +
        the resume log — starting the same backup again continues where it left
        off (P0.1 resumable). No effect on a restore/verify."""
        with self._lock:
            if self._mode != "backup":
                return
            self._pause_requested = True
        self._stop.set()

    def forget_paused(self, dest: str) -> None:
        """A PAUSED backup of ``dest`` that its owner (the backup export, R701) has cancelled
        reads ``cancelled`` from now on, so nothing offers to resume it. Nothing else changes:
        not a running job, not another folder's, not a restore or a verify."""
        with self._lock:
            if (
                self._state == "paused"
                and self._mode == "backup"
                and self._dest is not None
                and not self._alive()
                and self._dest_key(self._dest) == self._dest_key(dest)
            ):
                self._state = "cancelled"
                self._pause_requested = False

    def _cleanup_partial(self, destp: Path) -> None:
        # The files this build recorded as its own go, and its log with them; whatever else
        # is in the folder stays, an earlier backup above all. When the record cannot tell
        # whose the files are, they stay too (never mistakable for a good backup: no manifest).
        from src.backup.stream_backup import cleanup_cancelled_build

        cleanup_cancelled_build(destp)

    def status(self) -> dict:
        with self._lock:
            return {
                "state": self._state,
                "mode": self._mode,
                "dest": self._dest,
                "progress": dict(self._progress),
                "error": self._error,
                "summary": self._summary,
                "running": self._alive(),
                "started_at": self._started_at,
            }

    #: How many completed exports' facts are held. An operator makes a handful of
    #: exports in one sitting; this is a bound on memory, not a feature.
    _DONE_BACKUPS_KEPT = 16

    @staticmethod
    def _dest_key(dest: str | os.PathLike[str]) -> str | None:
        try:
            return str(Path(dest).resolve())
        except OSError:
            return None

    def _remember_backup(self, destp: Path, kept: dict[str, Any]) -> None:
        """Hold a completed backup's summary by folder. Call under ``self._lock``."""
        key = self._dest_key(destp)
        if key is None:
            return
        self._done_backups.pop(key, None)
        self._done_backups[key] = kept
        while len(self._done_backups) > self._DONE_BACKUPS_KEPT:
            self._done_backups.pop(next(iter(self._done_backups)))

    def backup_status_for(self, dest: str | os.PathLike[str]) -> dict:
        """The status to describe ONE export folder with.

        The live status when it IS a completed backup of that folder; otherwise that
        folder's completed backup from :attr:`_done_backups`, in the same shape; and
        otherwise the live status as it is, which ``export_facts`` then refuses as not
        belonging to the folder. Never another folder's numbers: the lookup is by the
        folder's own resolved path.
        """
        st = self.status()
        key = self._dest_key(dest)
        if key is None:
            return st
        if (
            st.get("mode") == "backup"
            and st.get("state") == "done"
            and st.get("dest")
            and self._dest_key(str(st["dest"])) == key
        ):
            return st
        with self._lock:
            kept = self._done_backups.get(key)
        if kept is None:
            return st
        return {"mode": "backup", "state": "done", "dest": key, "summary": kept}


def _rebuild_running() -> bool:
    """Whether the R702 rebuild job runs (it switches the library file). A registry that cannot be read is not a rebuild."""
    try:
        from src.database.rebuild import REBUILD_JOB

        return REBUILD_JOB.status().get("state") == "running"
    except Exception:  # noqa: BLE001 - the class is not needed: an unreadable registry starts nothing new either way
        return False


_MANAGER: VolumeBackupManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_volume_manager() -> VolumeBackupManager:
    """Process-wide singleton so the job is visible across requests + in /api/jobs."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = VolumeBackupManager()
        return _MANAGER
