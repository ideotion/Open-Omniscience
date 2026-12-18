"""
Backend re-index JOB: a pausable, task-manager-visible whole-corpus re-index
(keyword-engine optimization Phase 1.1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE PAIN (maintainer, field test): re-indexing the whole corpus was driven by a
CLIENT loop (`_reindexAllLoop`, deleted in #2317 → /api/insights/reindex-all) with NO
persisted cursor — closing the browser tab stopped it, and a re-open restarted
from article 0. On a large corpus that is the "keep the tab open for hours / lose
all progress" trap.

THE FIX: move the re-index OFF the browser loop into a server-side background JOB,
mirroring the download/import managers (DumpDownloadManager / NewsletterImportManager):
a worker thread, pause via a stop-event, RESUME from a PERSISTED on-disk cursor (the
last article id processed) so it survives an app restart, progress + a rule-of-three
ETA, surfaced in /api/jobs.

It is a DB-WRITER job (kind="reindex"): it drives :func:`reindex_all_batch`, whose
per-article ``index_article`` takes the SINGLE-WRITER GATE on each flush/commit and
RELEASES it between articles — so a live scrape interleaves cooperatively (never a
silent collision, never a multi-hour gate hold). ZERO network (pure DB work).

Re-index is idempotent (``index_article`` rewrites the difference with exact counter
deltas), so a resumed/restarted run never double-counts or loses keyword rows — the
correctness net beneath the persisted cursor.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

from src.monitoring.engine_text import engine_text
from src.monitoring.engine_text import is_pool_timeout

# Articles per reindex_all_batch page. The cursor is persisted after each page, so a crash loses at most this many articles
# of *progress* (never data — the re-index is idempotent). A pause, a cancel or an exclusive hold ends a page at its next
# precompute-window boundary (``_page_should_stop``), so a wider page does not make them wait longer than one window.
# Row 1032 (audit D5-1): three precompute windows (store._PRECOMPUTE_WINDOW = 500), never fewer than one. At 300 a page
# was ONE window short of full, so the next window's extraction never overlapped this one's writing (R723's pipeline works
# inside a call) -- measured 1.43x of the job's gap to the import drain, beside the per-article commit's 2.14x.
_PRECOMPUTE_WINDOWS_PER_PAGE = 3
_BATCH = 1500
_STATE_FILE = "reindex_job.json"

#: How often to re-check whether an exclusive operation still owns the machine.
#: The wait is on the stop event, so pause/cancel stay instant regardless.
_EXCLUSIVE_POLL_S = 5.0


def _default_session():
    from src.database.session import SessionLocal

    return SessionLocal()


def _default_extractor():
    from src.analytics.extract import get_extractor

    return get_extractor("baseline")


def _articles_to_reindex(session, article_model) -> int:
    """The articles a pass can finish: every article but the stand-ins (the place-holders a salvage copy writes at a lost id), which the pass
    skips. A total that counted them would leave the progress one short of it for every stand-in, so it never reached 100 %."""
    from src.database.stand_in import stand_in_article_count

    return max(0, int(session.query(article_model.id).count()) - stand_in_article_count(session))



def _collector_idle() -> bool:
    """Nothing else is writing: the collector is not running and no exclusive window is open. The import drain's own test
    (``backup_v2._reindex_resume_worker``); an unreadable scheduler is never "idle"."""
    try:
        from src.scheduler.runner import exclusive_window_open, get_scheduler

        if get_scheduler().is_running():
            return False
        return not exclusive_window_open()
    except Exception:  # noqa: BLE001 - an unreadable scheduler is never "idle"
        return False


def job_batch_settings() -> tuple[int, float, Callable[[int, float], bool] | None]:
    """``(commit_batch, hold_target_s, should_flush)`` for one page of the job, by the import drain's rules (row 1032).

    The job used to commit after every article (``OO_REINDEX_COMMIT_BATCH``'s default of 1, kept "byte-identical" until
    someone measured): one fsync through the codec per article, 2.14x of its gap to the drain. The drain has since
    measured and shipped batched commits with identical output (row 529), under rules that keep the single-writer gate
    short for whoever else writes:

    * collector idle (row 446): the owned width (500, the precompute window) under the owned hold target (30 s), re-read
      at every flush question, so the batch falls back to the general target the moment the collector starts;
    * collector running (R724): the import's width (200, or ``OO_REINDEX_COMMIT_BATCH`` when wider) under the
      collecting hold target (2 s); a collecting target of 0 is the old rule (that env var's width, no policy).

    A queued writer ends any batch after about a second (the policy's own rule). Nothing else changes: the same
    ``index_article`` writes the same rows, the batched path's rollback-then-redo-per-article keeps a failure from
    dropping its batch-mates, and no stage, indexer or index window is involved."""
    from src.backup.merge import (
        default_reindex_commit_batch,
        import_reindex_commit_batch,
        reindex_collecting_hold_target_s,
        reindex_flush_policy,
        reindex_hold_target_s,
        reindex_owned_commit_batch,
        reindex_owned_hold_target_s,
    )

    if _collector_idle():
        hold_target = reindex_hold_target_s()
        owned_target = reindex_owned_hold_target_s()
        if owned_target > hold_target:
            return (
                reindex_owned_commit_batch(),
                owned_target,
                reindex_flush_policy(hold_target, owned_target_s=owned_target, owned=_collector_idle),
            )
        return import_reindex_commit_batch(), hold_target, reindex_flush_policy(hold_target)
    hold_target = reindex_collecting_hold_target_s()
    if hold_target > 0:
        return max(import_reindex_commit_batch(), default_reindex_commit_batch()), hold_target, reindex_flush_policy(hold_target)
    return default_reindex_commit_batch(), hold_target, None


class ReindexJobManager:
    """ONE pausable server-side whole-corpus re-index at a time. Progress is a CURSOR
    (the last article id processed), persisted to ``data_dir()`` so a resume survives
    an app restart; the re-index's idempotency is the correctness net."""

    def __init__(self, *, state_path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state = "idle"  # idle|running|paused|done|error|cancelled
        self._cursor = 0  # after_id: the last article id processed (resume point)
        self._total = 0  # total articles at start (for percent + ETA)
        self._done = 0  # articles processed so far (for percent + ETA)
        self._done_at_start = 0  # _done when the current run began (honest run-rate ETA)
        self._mentions_at_start = 0  # same, for the keywords/h rate
        self._parked = False  # yielding to an exclusive operation (a restore owns the machine)
        self._tally: dict[str, int] = {}  # reindexed / failed / pruned / kept_curated
        self._error: str | None = None
        # Whether the failure was the connection pool timing out. Classified where it happens: the record keeps a driver error by class
        # only, so the release run could no longer recognise it from the words.
        self._pool_timeout = False
        self._cancelled = False
        self._scope = "full"  # "full" (keywords + when/where/who + sentiment) | "keywords"
        self._prune_after = False  # chain prune_orphan_keywords at the end (the cleanup flow)
        self._started_at: float | None = None
        self._session_factory = None  # test seam
        self._extractor = None  # test seam
        self._state_path_override = state_path
        self._load_persisted()

    # -- persistence -------------------------------------------------------- #
    def _state_path(self) -> Path:
        if self._state_path_override is not None:
            return self._state_path_override
        from src.paths import data_dir

        return data_dir() / _STATE_FILE

    def _save(self) -> None:
        """Persist the resume cursor (best-effort; a write hiccup never breaks the job)."""
        try:
            p = self._state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps(
                    {
                        "cursor": self._cursor,
                        "total": self._total,
                        "done": self._done,
                        "tally": self._tally,
                        "state": self._state,
                        "scope": self._scope,
                        "prune_after": self._prune_after,
                    }
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _clear_state(self) -> None:
        try:
            self._state_path().unlink(missing_ok=True)
        except OSError:
            pass

    def _load_persisted(self) -> None:
        """On first construction (app start), restore an INTERRUPTED re-index as PAUSED
        so the user can resume it from the task manager / Settings."""
        try:
            d = json.loads(self._state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if d.get("state") not in ("running", "paused"):
            return
        self._cursor = max(0, int(d.get("cursor") or 0))
        self._total = max(0, int(d.get("total") or 0))
        self._done = max(0, int(d.get("done") or 0))
        self._tally = {str(k): int(v) for k, v in (d.get("tally") or {}).items()}
        self._scope = "keywords" if d.get("scope") == "keywords" else "full"
        self._prune_after = bool(d.get("prune_after"))
        self._state = "paused"  # an interrupted run is resumable, never silently lost

    # -- lifecycle ---------------------------------------------------------- #
    def _alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _count_articles(self, session_factory) -> int:
        """Total articles (for percent + ETA), computed up front so the first status
        the UI sees already carries it. Best-effort: a transient failure leaves 0 and
        the worker recomputes (never blocks the job from starting)."""
        try:
            from src.database.models import Article

            sess = (session_factory or _default_session)()
            try:
                return _articles_to_reindex(sess, Article)
            finally:
                sess.close()
        except Exception:  # noqa: BLE001 - a count hiccup must never stop the re-index
            return 0

    def _before_start(self) -> tuple:
        """Everything ``start()`` writes on the manager, as it is now: put back as one by ``_put_back`` when the worker cannot be started
        (row 849). Each field is written out, here and there; a test compares both with what ``start()`` assigns."""
        return (
            self._thread, self._cancelled, self._state, self._scope, self._prune_after, self._cursor, self._done, self._done_at_start,
            self._mentions_at_start, self._total, self._tally, self._error, self._pool_timeout, self._started_at,
            self._session_factory, self._extractor,
        )

    def _put_back(self, saved: tuple) -> None:
        (
            self._thread, self._cancelled, self._state, self._scope, self._prune_after, self._cursor, self._done, self._done_at_start,
            self._mentions_at_start, self._total, self._tally, self._error, self._pool_timeout, self._started_at,
            self._session_factory, self._extractor,
        ) = saved

    def start(
        self,
        *,
        scope: str = "full",
        prune_after: bool = False,
        restart: bool = False,
        _session_factory=None,
        _extractor=None,
        _cursor: int = 0,
        _total: int = 0,
        _done: int = 0,
    ) -> dict:
        """Launch the worker. RuntimeError if a re-index is already running. ``scope``
        ("full" | "keywords") selects whether to recompute when/where/who + sentiment
        or keywords only; ``_cursor`` (resume) is the article id to continue AFTER;
        ``prune_after`` chains the orphan-keyword GC when the pass completes (cleanup).

        A RESUMABLE RUN IS CONTINUED, NOT SILENTLY DISCARDED (field report 2026-08-12:
        "I could not resume the keyword reindexing, in consequence the sequence has
        started all over again. Just lost 24h"). The persistence was never the problem
        -- an interrupted run restores as paused with its cursor intact. The problem was
        that ``start()`` defaulted ``_cursor`` to 0, and the ONLY control on the Settings
        surface calls ``start()``: the button a user reaches for threw away a day of work
        without a word, while the resume lived in the task manager where nobody looked.

        So the SAFE thing is now the default and the destructive one is explicit:
        a paused/errored run with the same scope and prune setting is CONTINUED from its
        cursor; one with DIFFERENT settings is refused by name rather than discarded; and
        starting over requires ``restart=True``, said out loud.
        """
        with self._lock:
            if self._alive():
                raise RuntimeError("A re-index is already running.")
            resumable = self._cursor > 0 and self._state in ("paused", "error")
            if resumable and _cursor <= 0 and not restart:
                if (self._scope == ("keywords" if scope == "keywords" else "full")
                        and self._prune_after == prune_after):
                    # Same run, continue it. The tally carries forward for free: the
                    # _cursor > 0 branch below leaves it alone.
                    _cursor, _total, _done = self._cursor, self._total, self._done
                else:
                    raise RuntimeError(
                        f"A different re-index is paused at {self._cursor:,} of "
                        f"{self._total:,} articles (scope {self._scope}"
                        f"{', pruning' if self._prune_after else ''}). Resume or cancel "
                        "it first, or start over explicitly to discard that progress."
                    )
            # Row 849: what the job is now, to put back if the worker cannot be started (see the end of this block).
            before = self._before_start()
            was_stopped = self._stop.is_set()
            self._stop.clear()
            self._cancelled = False
            self._state = "running"
            self._scope = "keywords" if scope == "keywords" else "full"
            self._prune_after = prune_after
            self._cursor = max(0, _cursor)
            self._done = max(0, _done)
            self._done_at_start = self._done
            # Same discipline as _done_at_start: the rate is over THIS run only.
            self._mentions_at_start = self._tally.get("mentions_written", 0) if _cursor > 0 else 0
            self._total = max(0, _total)
            if _cursor <= 0:
                self._tally = {}
            self._error = None
            self._pool_timeout = False
            self._started_at = time.monotonic()
            self._session_factory = _session_factory
            self._extractor = _extractor
            if not self._total:
                self._total = self._count_articles(_session_factory)
            self._save()
            try:
                self._thread = threading.Thread(target=self._run, daemon=True, name="reindex-job")
                self._thread.start()
            except Exception:  # not BaseException: an interrupt can land after the worker exists, and that run must stay "running"
                # Row 849: no worker runs (the interpreter answers "can't start new thread" when the process is out of them), so the job
                # must not say "running", in memory or in the state file. Left that way, resume() refused it ("Nothing paused") and the
                # next start() no longer saw the paused run and began again at article 0. Everything is put back, the file included,
                # and the failure goes to the caller as it did.
                self._put_back(before)
                if was_stopped:
                    self._stop.set()
                if self._state in ("idle", "done", "cancelled"):
                    self._clear_state()  # these states keep no file (a finished or cancelled run clears it)
                else:
                    self._save()
                raise
            return self.status()

    def _run(self) -> None:
        try:
            from src.analytics.corpus_epoch import bump_corpus_epoch
            from src.analytics.reindex_parallel import DrainPool
            from src.analytics.store import (
                prune_orphan_keywords,
                reconcile_article_language,
                reconcile_keyword_entity_status,
                reconcile_keyword_language,
                reindex_all_batch,
            )
            from src.database.corpus_lease import corpus_lease
            from src.database.models import Article

            session = (self._session_factory or _default_session)()
            extractor = self._extractor or _default_extractor()
            # Row 1032 (audit D5-1): ONE worker pool for the whole run, as the import drain keeps one for its whole drain
            # (row 416), instead of a fresh pool -- and a fresh load of every dictionary in every worker -- per page.
            # Released while an import owns the machine (it needs the memory), closed when the run ends however it ends.
            drain_pool = DrainPool()
            try:
                with self._lock:
                    if not self._total:
                        self._total = _articles_to_reindex(session, Article)
                    after = self._cursor
                    self._save()
                # Seeded from what a previous run already persisted, so a resume CONTINUES
                # the totals rather than restarting them (the tally is int-only on reload;
                # this keeps the sub-second remainder for the rest of this process).
                _phase_s = {
                    k: float(self._tally.get(k, 0))
                    for k in ("seconds_loading", "seconds_extracting", "seconds_writing")
                }
                # ONE corpus-epoch bump per RUN, not one per 300-article page (PERF/F3,
                # 2026-09-21 audit docs/audit/15). Each bump takes the single-writer gate
                # and commits its own row, so on the field's 1.28 M-article backlog the
                # paged loop bought ~4,270 gate acquisitions for what
                # ``bump_corpus_epoch`` itself documents as ONE logical mutation ("never
                # in a per-row loop"). TWO bumps, not one: the START bump invalidates any
                # rollup built before this run, and the END bump (in the `finally` below)
                # invalidates a rollup snapshot taken WHILE the run was in flight -- which
                # the per-page bumping used to do by accident and a start-only bump would
                # silently stop doing. Both are best-effort by the bump's own contract: a
                # failure to coordinate a cache must never break a re-index.
                bump_corpus_epoch(session, reason="reindex_job:start")
                while True:
                    if self._stop.is_set():
                        break
                    self._yield_to_exclusive(drain_pool)
                    if self._stop.is_set():
                        break
                    # The lease the atomic swap waits on. Around the BATCH, not the run:
                    # a parked worker must hold nothing, or a restore would wait out a
                    # job that is deliberately doing nothing and then refuse.
                    # The measured split, accumulated into the tally so a run that is
                    # STILL slow says WHICH phase owns it -- extracting (CPU, now
                    # pooled), writing (the serial DB apply), or loading (bodies through
                    # the codec). Three very different fixes, and guessing between them
                    # is what made this single-core for as long as it was. Whole
                    # seconds: _load_persisted int()s every tally value, so a float
                    # would silently truncate across a restart anyway.
                    st: dict = {}
                    # THE WRITER THAT ARRIVES (write-gate holds, 2026-10-16). ``commit_batch`` is the CEILING on a batch; the
                    # batch holds the single-writer gate from its first article to its commit, and the policy ends it at the hold
                    # target or when a writer is queued, so a save from the UI waits about a second. Row 1032 (audit D5-1): the
                    # width and the policy are the import drain's own (:func:`job_batch_settings`), where it committed after every
                    # article (2.14x of its measured gap to the drain). Resolved per page, not once: the collector may start or
                    # stop, and the operator may change the knobs, during a run that lasts days. A failure to build them ends the
                    # run loudly (the error state below) rather than silently putting the count-only rule back.
                    commit_batch, hold_target_s, flush_policy = job_batch_settings()
                    with corpus_lease("reindex"):
                        r = reindex_all_batch(
                            session,
                            extractor=extractor,
                            limit=_BATCH,
                            after_id=after,
                            scope=self._scope,
                            commit_batch=commit_batch,
                            stats=st,
                            bump_epoch=False,
                            should_flush=flush_policy,
                            drain_pool=drain_pool,
                            should_stop=self._page_should_stop,
                        )
                    from src.database import after_shutdown as _after_shutdown

                    if _after_shutdown.refused_kind() is not None:
                        # Row 1067 (final read of #2695): the shutdown closed the database to this run mid-page. The page's
                        # per-article writes were refused and counted as failed, so its last id is NOT a committed cursor: the
                        # run ends here as paused at the cursor saved after the previous page, and a resume redoes this page.
                        raise _after_shutdown.WriteAfterShutdownRefused("reindex page cut by the shutdown")
                    after = int(r["last_id"])
                    if drain_pool._closed:
                        # A page stopped with a window computing ahead closes the pool for good, so that window cannot start
                        # another; the run's next page gets a fresh one rather than running serial (row 1032).
                        drain_pool = DrainPool()
                    with self._lock:
                        self._tally["reindexed"] = self._tally.get("reindexed", 0) + int(r["reindexed"])
                        self._tally["failed"] = self._tally.get("failed", 0) + int(r["failed"])
                        self._tally["mentions_written"] = (
                            self._tally.get("mentions_written", 0)
                            + int(st.get("mentions_written", 0) or 0)
                        )
                        # How the batches ended, and under which rule: commits that landed, how many the policy ended early, the
                        # target in force (0 = the count-only rule, so 0 early commits beside a raised width is then expected and
                        # not a policy that never fired) and the longest hold of the gate by one batch. Whole numbers (the tally's
                        # int-only reload): milliseconds, the longest kept as a maximum across pages and not summed.
                        for _k in ("batch_commits", "early_batch_commits"):
                            self._tally[_k] = self._tally.get(_k, 0) + int(st.get(_k, 0) or 0)
                        self._tally["hold_target_ms"] = int(round(hold_target_s * 1000))
                        self._tally["commit_batch"] = int(commit_batch)  # the width this page ran at (row 1032)
                        _longest = st.get("longest_batch_s")
                        if _longest is not None:
                            self._tally["longest_batch_ms"] = max(self._tally.get("longest_batch_ms", 0), int(round(float(_longest) * 1000)))
                        for _k, _s in (("seconds_loading", "load_s"),
                                       ("seconds_extracting", "precompute_s"),
                                       ("seconds_writing", "apply_s")):
                            _v = st.get(_s)
                            if _v is not None:
                                # Accumulate in FLOAT and round only on the way out.
                                # Rounding each batch and summing those would floor every
                                # sub-second batch to 0 -- over the thousands of batches a
                                # million-article run takes, a real cost would report as
                                # none at all, which is worse than not measuring it.
                                _phase_s[_k] += float(_v)
                                self._tally[_k] = int(round(_phase_s[_k]))
                        self._done += int(r["reindexed"]) + int(r["failed"])
                        self._cursor = after
                        self._save()
                    if r["done"]:
                        break
                # Chain the orphan-keyword GC only on a COMPLETE pass (the cleanup flow);
                # a paused/cancelled run leaves pruning for when it finishes.
                completed = not self._stop.is_set()
                if completed and self._prune_after:
                    # UNBOUNDED here (budget_s=0): the user explicitly asked for the
                    # cleanup and this worker thread is already pausable/cancellable —
                    # the P1.12 soft deadline is for the AUTOMATIC background passes.
                    pr = prune_orphan_keywords(session, budget_s=0)
                    with self._lock:
                        self._tally["pruned"] = int(pr.get("pruned", 0))
                        self._tally["kept_curated"] = int(pr.get("kept_curated", 0))
                        self._save()
                if completed:
                    # P4.2: re-language keywords to their signature-majority article
                    # language (index_article never reconciles the first-write tag), so a
                    # cleanup also makes the stored language truthful.
                    rl = reconcile_keyword_language(session)
                    with self._lock:
                        self._tally["relanguaged"] = int(rl.get("relanguaged", 0))
                        self._save()
                if completed:
                    # Audit finding 2026-07-17: _get_or_create_keyword only ever UPGRADES
                    # a keyword to an entity, never downgrades -- so a cleanup also
                    # reconciles any stale is_entity flag that can no longer be a valid
                    # acronym under the current (2026-06-16) rule.
                    re_ = reconcile_keyword_entity_status(session)
                    with self._lock:
                        self._tally["entity_downgraded"] = int(re_.get("downgraded", 0))
                        self._save()
                if completed:
                    # Unknown-language articles: deduce a language (text detector first,
                    # then the article's own keyword-language majority) into the DEDUCED
                    # channel only — never overwriting an asserted language. Bounded +
                    # resumable, so drain it in batches until done.
                    total_lang = {"set_by_text": 0, "set_by_keywords": 0}
                    after = 0
                    while not self._stop.is_set():
                        al = reconcile_article_language(session, limit=500, after_id=after)
                        total_lang["set_by_text"] += int(al.get("set_by_text", 0))
                        total_lang["set_by_keywords"] += int(al.get("set_by_keywords", 0))
                        after = int(al.get("last_id", 0))
                        if al.get("done") or not al.get("scanned"):
                            break
                    with self._lock:
                        self._tally["article_language_deduced"] = (
                            total_lang["set_by_text"] + total_lang["set_by_keywords"]
                        )
                        self._save()
                if completed:
                    # Phase 1.4: refresh the planner stats after the big keyword-table
                    # churn (+ merge any FTS segments) so post-cleanup queries are fast.
                    from src.database.fts import optimize_after_bulk

                    optimize_after_bulk(session)
                with self._lock:
                    if self._stop.is_set():
                        self._state = "cancelled" if self._cancelled else "paused"
                    else:
                        self._state = "done"
                    self._save()
                    if self._state in ("done", "cancelled"):
                        self._clear_state()
                # Row 553: the library-change notice is read from the stamps this pass rewrote, however it ended.
                from src.analytics.engine_change import invalidate as _forget_library_change

                _forget_library_change()
            finally:
                # THE CLOSING HALF of the once-per-run bump above. In the `finally` so a
                # pause, a cancel and a crash all land it: every article this run DID
                # re-index is committed and its changed rows rewritten, so a rollup that
                # snapshotted mid-run must be invalidated whatever ended the run. Its own
                # try/except because a `finally` may run on an already-broken session and
                # a cache-coordination write must never replace the real error.
                try:
                    if self._done > self._done_at_start:
                        bump_corpus_epoch(session, reason="reindex_job:end")
                except Exception:  # noqa: BLE001 - never let the epoch bump mask a failure
                    pass
                with contextlib.suppress(Exception):  # closing the workers must never replace the real error
                    drain_pool.close()
                session.close()
        except Exception as exc:  # noqa: BLE001 - surface the failure, never crash the thread
            from src.database.after_shutdown import WriteAfterShutdownRefused

            if isinstance(exc, WriteAfterShutdownRefused):
                # Row 1067 (security read B of #2695): the app's shutdown closed the database to this run after ending its workers.
                # That is an interruption, not a failure: kept as paused at its last committed cursor, so the next start offers to
                # resume it, as for a run the process ended (``_load_persisted``).
                with self._lock:
                    self._state = "paused"
                    self._save()
                return
            with self._lock:
                self._state = "error"
                self._error = engine_text(exc)
                self._pool_timeout = is_pool_timeout(exc)
                self._save()

    def _page_should_stop(self) -> bool:
        """Asked at each precompute window of a page (row 1032): a pause, a cancel, or an operation that wants the machine
        (a restore's ``hold_exclusive``, which the lease the swap waits on also follows) ends the page at the next window
        boundary, at most one window (500 articles) away, instead of after the whole page."""
        if self._stop.is_set():
            return True
        try:
            from src.scheduler.runner import get_scheduler

            return bool(get_scheduler().holds_exclusive())
        except Exception:  # noqa: BLE001 - an unreadable hold never stops a page; the page-boundary yield still runs
            return False

    def _yield_to_exclusive(self, drain_pool=None) -> None:
        """Block between batches while an exclusive operation owns the machine.

        Row 1032: the run's kept worker pool (``drain_pool``) is released before parking, so its idle workers do not hold
        their memory through the import that owns the machine; the next page starts a fresh one.

        A restore claims the machine via ``BackgroundScheduler.hold_exclusive()``
        and, on that premise, takes all cores and an enlarged page cache. That
        hold gated ``run_now()`` and nothing else, so THIS job -- a second entry
        point that starts equivalently heavy work -- ran straight through it. It
        is not hypothetical: the 2026-08-04 field import recorded
        ``owns_the_machine: true`` and then logged two ``reindex_resume``
        milestones INSIDE its own merge, competing for CPU and disk with the
        operation that believed it was alone. Same shape as the 2026-07-24
        ``run_now`` finding, one module over: a pause that only stops the primary
        loop is honest-sounding and incomplete.

        Waiting, not aborting: the import is transient and this job is
        cursor-persisted, so yielding costs a delay and nothing else. The wait is
        on ``self._stop``, so pause/cancel stay instant while parked.
        """
        try:
            from src.scheduler.runner import get_scheduler

            scheduler = get_scheduler()
        except Exception:  # noqa: BLE001 - never let a scheduler import failure stall the job
            return
        try:
            while not self._stop.is_set():
                try:
                    if not scheduler.holds_exclusive():
                        return
                except Exception:  # noqa: BLE001 - an unreadable hold must not park us forever
                    return
                with self._lock:
                    self._parked = True
                if drain_pool is not None:
                    drain_pool.release()  # idempotent: nothing to close on the next poll
                self._stop.wait(_EXCLUSIVE_POLL_S)
        finally:
            # ALWAYS clear, on every exit path -- a stuck `parked` flag would
            # report the job as yielding long after it resumed.
            with self._lock:
                self._parked = False

    def pause(self) -> None:
        self._stop.set()  # the worker stops between batches; state -> paused (persisted)

    def resume(self) -> dict:
        with self._lock:
            if self._state not in ("paused", "error", "cancelled"):
                raise RuntimeError("Nothing paused to resume.")
            sf, ex = self._session_factory, self._extractor
            cur, tot, done, pa, sc = self._cursor, self._total, self._done, self._prune_after, self._scope
            tally = dict(self._tally)
            # Row 843: the start and the carry are ONE step under the lock (it is re-entrant). The worker takes this lock before it reads or
            # writes anything, so it waits here. Carried after the lock was given back, a worker that got ahead lost its own counts to the
            # old tally, and one that had already finished had its cleared state file written again (as "done").
            out = self.start(
                scope=sc, prune_after=pa, _session_factory=sf, _extractor=ex, _cursor=cur, _total=tot, _done=done
            )
            self._tally = tally  # carry the prior tally forward (progress continues)
            self._save()
            return out

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
        self._stop.set()
        if not self._alive():  # already idle/paused — clear the persisted state now
            with self._lock:
                self._state = "cancelled"
                self._clear_state()

    def status(self) -> dict:
        with self._lock:
            total = self._total
            done = self._done
            eta_s = None
            # Honest run-rate ETA: rate over THIS run only (done since it started),
            # so a resume's prior progress never inflates the estimate.
            recent = done - self._done_at_start
            elapsed_run = (
                max(0.001, time.monotonic() - self._started_at)
                if self._started_at is not None
                else None
            )
            if elapsed_run is not None and recent > 0 and total and done < total:
                rate = recent / elapsed_run  # articles/s (rule of three)
                if rate > 0:
                    eta_s = round((total - done) / rate)
            # SPEED, in both units the operator thinks in (field ask 2026-08-12: "add a
            # keyword average per hour so users can estimate the current speed"). The
            # job iterates ARTICLES, so that rate is exact; keywords/h is the mention
            # rows the articles this run finished NOW HOLD over the same window (rows a re-index
            # found unchanged and left alone are counted: this is NOT a write rate, which is
            # the drain's mentions_updated + mentions_added + mentions_removed). A real
            # measurement of the same work, not the article rate multiplied by an assumed average.
            # Both over THIS run only (a resume's prior progress would inflate them), and both
            # None until there is something real to divide -- never a fabricated 0/h.
            articles_per_hour = keywords_per_hour = None
            if elapsed_run is not None and recent > 0:
                articles_per_hour = round(recent / elapsed_run * 3600.0, 1)
                mentions = self._tally.get("mentions_written", 0) - self._mentions_at_start
                if mentions > 0:
                    keywords_per_hour = round(mentions / elapsed_run * 3600.0, 1)
            return {
                "state": self._state,
                "articles_total": total,
                "articles_done": done,
                "percent": round(100 * done / total, 1) if total else 0.0,
                "tally": dict(self._tally),
                "eta_seconds": eta_s,
                # Speed in both units the operator thinks in. None until real.
                "articles_per_hour": articles_per_hour,
                "keywords_per_hour": keywords_per_hour,
                "scope": self._scope,
                "prune_after": self._prune_after,
                "error": self._error,
                "pool_timeout": self._pool_timeout,
                "running": self._alive(),
                # A parked job is running and making no progress ON PURPOSE. Without
                # this the task manager shows "running" with a frozen counter, which
                # is exactly the signature of the stall this yielding was added to
                # avoid -- say which one it is rather than let the two look alike.
                "parked_for_exclusive": self._parked,
            }


_MANAGER: ReindexJobManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_reindex_manager() -> ReindexJobManager:
    """Process-wide singleton so the job is visible across requests + in /api/jobs."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = ReindexJobManager()
        return _MANAGER
