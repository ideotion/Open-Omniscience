"""The background CONFIRM of articles an import carried by a sample (row 1085, R1041, R1055).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

An article carried by a sample (``src/backup/sample_check.py``) holds rows another engine wrote, checked only through its group's
sample. This worker re-analyses each such article with this machine's engine, through the same re-index the post-import drain
runs (``reindex_articles``, which rewrites only the rows that differ and stamps the article as analysed here), and then removes its
mark. It counts the articles whose rows came out the same and those where something was replaced.

WHAT IT GUARANTEES (R1055):

* It runs only when the person starts it, and stops when they stop it. A start is remembered (``derived_meta``), so after a restart
  it resumes where it stopped; a stop forgets it.
* It touches only marked articles: the ids come from ``article_sample_checks`` and from nothing else.
* An article keeps its mark until its own confirmation has committed: the mark goes only once the article's stamp no longer says
  "carried by a sample" (``carried_from_batch < 0``), so a stop, a crash or a failed article leaves the mark where it was.
* It never works while an import owns the machine, and holds a corpus lease across each chunk (as the screening worker does).
"""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import Any

from src.database.corpus_lease import corpus_lease
from src.monitoring.secret_scrub import log_failure
from src.shared import import_owns_the_machine as _import_owns_the_machine

_LOG = logging.getLogger(__name__)

#: Articles re-analysed per chunk (one lease, one comparison read before and after).
CHUNK = 200

#: The ``derived_meta`` key that remembers a start across a restart.
REQUESTED_KEY = "sample_confirm:requested"

_POLL_S = 2.0

_YIELDED = -1

_HALF_STAMP = {"kw": "article_index_stamps", "www": "article_www_stamps"}

#: A mark is LIVE until an ordinary pass over the article (the drain, Clean up keywords, a single re-index) has re-stamped its half:
#: that pass writes ``carried_from_batch`` NULL, and the mark then says nothing. A half with NO stamp (a pass that removed it without
#: re-analysing, or an identity it could not compute) keeps its mark live: some of its rows may still be the carried ones. Every reader
#: counts live marks only, and the confirm removes a mark exactly when it stops being live. ``m`` is the ``article_sample_checks`` alias.
LIVE_MARK_SQL = (
    "(CASE m.half"
    " WHEN 'kw' THEN NOT EXISTS (SELECT 1 FROM article_index_stamps s WHERE s.article_id = m.article_id"
    " AND (s.carried_from_batch IS NULL OR s.carried_from_batch >= 0))"
    " WHEN 'www' THEN NOT EXISTS (SELECT 1 FROM article_www_stamps s WHERE s.article_id = m.article_id"
    " AND (s.carried_from_batch IS NULL OR s.carried_from_batch >= 0))"
    " ELSE 1 END)"
)


def _default_session():
    from src.database.session import SessionLocal

    return SessionLocal()


def marked_counts(session: Any) -> dict[str, int]:
    """How many articles carry a mark, per half and in all (an article marked for both halves counts once in ``articles``)."""
    from sqlalchemy import text

    rows = session.execute(text(f"SELECT m.half, COUNT(*) FROM article_sample_checks m WHERE {LIVE_MARK_SQL} GROUP BY m.half")).fetchall()  # noqa: S608  # nosec B608 # a module constant
    out = {"kw": 0, "www": 0}
    for half, n in rows:
        if half in out:
            out[half] = int(n)
    out["articles"] = int(session.execute(text(
        f"SELECT COUNT(DISTINCT m.article_id) FROM article_sample_checks m WHERE {LIVE_MARK_SQL}"  # noqa: S608  # nosec B608 # a module constant
    )).scalar() or 0)
    return out


def marked_ids(session: Any, after: int, limit: int) -> list[int]:
    from sqlalchemy import text

    return [
        int(r[0]) for r in session.execute(
            text("SELECT DISTINCT article_id FROM article_sample_checks WHERE article_id > :a ORDER BY article_id LIMIT :n"),
            {"a": int(after), "n": int(limit)},
        )
    ]


def _canonical_rows(session: Any, ids: list[int]) -> dict[int, dict]:
    from src.backup import sample_check as sc
    from src.database.country_form import CountryCode

    to_python = CountryCode().process_result_value
    raw = session.connection().connection.dbapi_connection
    return {
        aid: {
            half: sc.canonical(raw, "main", aid, half, country_sql=lambda _t, col, alias: f"{alias}.{col}",
                               to_country=lambda v: to_python(v, None))
            for half in sc.HALVES
        }
        for aid in ids
    }


def _set_requested(session: Any, on: bool) -> None:
    from sqlalchemy import text

    if on:
        session.execute(text("INSERT OR REPLACE INTO derived_meta (key, value) VALUES (:k, '1')"), {"k": REQUESTED_KEY})
    else:
        session.execute(text("DELETE FROM derived_meta WHERE key = :k"), {"k": REQUESTED_KEY})
    session.commit()


def requested(session: Any) -> bool:
    from sqlalchemy import text

    return session.execute(text("SELECT 1 FROM derived_meta WHERE key = :k"), {"k": REQUESTED_KEY}).first() is not None


class SampleConfirm:
    """The one worker that confirms marked articles. Its tallies are in memory; the marks themselves are the durable state."""

    def __init__(self, *, session_factory=None) -> None:
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False
        self._stop = threading.Event()
        # ``confirmed_same`` / ``replaced`` compare the rows before and after THIS run's pass; after a resume an article already
        # rewritten before the restart reads as the same. ``absent``: the article went (deleted) while marked.
        self._tally = {"confirmed_same": 0, "replaced": 0, "failed": 0, "absent": 0}
        self._state = "idle"
        self._error: str | None = None
        self._skip: set[int] = set()  # articles whose confirmation failed in this run: their marks stay, tried again next start
        self._after = 0
        self._dirty = False
        self._restart = False

    def _session(self):
        return (self._session_factory or _default_session)()

    def start(self, *, remember: bool = True) -> bool:
        """Start the worker (the person's start, or the resume of one after a restart). Returns whether this call started it."""
        with self._lock:
            if remember:
                s = self._session()
                try:
                    _set_requested(s, True)
                finally:
                    s.close()
            if self._running:
                # A start that lands while a run is ending (a stop, or the walk's end) is kept: the thread runs a fresh walk once this
                # one ends, decided under this lock in ``_run`` (the person's latest word wins).
                self._restart = True
                self._state = "running"
                return False
            self._running = True
            self._tally = dict.fromkeys(self._tally, 0)  # the tallies describe one run
            self._stop.clear()
            self._error = None
            self._state = "running"
            self._skip = set()
            self._after = 0
            self._restart = False  # a start left over from a thread that ended abnormally is this start, not one more walk
            self._thread = threading.Thread(target=self._run, name="oo-sample-confirm", daemon=True)
            try:
                self._thread.start()
            except Exception:
                self._running = False
                self._state = "idle"
                raise
            return True

    def stop(self, timeout: float | None = None, *, forget: bool = True) -> None:
        """Stop after the chunk in flight. ``forget`` (the person's stop) also forgets the start, so a restart does not resume."""
        with self._lock:
            self._stop.set()
            self._restart = False
            if forget:
                s = self._session()
                try:
                    _set_requested(s, False)
                finally:
                    s.close()
            t = self._thread
        if t is not None:
            t.join(timeout)

    def status(self) -> dict:
        # Read without the lock: start() and stop() hold it across a database write, and a status poll must not wait on that.
        state = "stopping" if self._running and self._stop.is_set() and not self._restart else self._state
        out: dict[str, Any] = {"state": state, **dict(self._tally)}
        if self._error:
            out["error"] = self._error
        s = self._session()
        try:
            out["marked"] = marked_counts(s)
        except Exception as exc:  # noqa: BLE001 - a store without the table has nothing marked
            log_failure(_LOG, "could not count the sample-checked articles", exc, level=logging.DEBUG)
            out["marked"] = {"kw": 0, "www": 0, "articles": 0}
        finally:
            s.close()
        return out

    def _one_chunk(self) -> int:
        """Confirm the next chunk: how many articles were tried (0 when none is left, ``_YIELDED`` when an import took the machine)."""
        from sqlalchemy import text

        from src.analytics.extract import get_extractor
        from src.analytics.store import _PRECOMPUTE_WINDOW, reindex_articles

        session = self._session()
        try:
            with corpus_lease("sample-confirm"):
                if _import_owns_the_machine():
                    return _YIELDED
                ids = [i for i in marked_ids(session, self._after, CHUNK) if i not in self._skip]
                if not ids:
                    return 0
                self._after = ids[-1]
                before = _canonical_rows(session, ids)
                session.rollback()  # end the read transaction before the re-index takes the write gate
                self._dirty = True  # rows may change from here: the epoch is bumped again when the run ends, however it ends
                stats: dict = {}
                reindex_articles(session, extractor=get_extractor("baseline"), article_ids=ids, commit_batch=50,
                                 workers=0, bump_epoch=False, should_stop=self._should_stop, stats=stats)
                # What the re-index actually walked (whole precompute windows), never a second look at the stop flag afterwards.
                reached = set(ids[: int(stats.get("windows_walked", 0) or 0) * _PRECOMPUTE_WINDOW])
                after = _canonical_rows(session, ids)
                # A mark goes only where its half's stamp no longer says "carried by a sample": the confirmation committed.
                marks = ",".join(str(int(i)) for i in ids)
                for half, table in _HALF_STAMP.items():
                    session.execute(text(
                        f"DELETE FROM article_sample_checks WHERE half = :h AND article_id IN ({marks})"  # noqa: S608  # nosec B608 # ints and a module literal only
                        f" AND NOT EXISTS (SELECT 1 FROM {table} s WHERE s.article_id = article_sample_checks.article_id"
                        " AND s.carried_from_batch < 0)"
                        f" AND EXISTS (SELECT 1 FROM {table} s WHERE s.article_id = article_sample_checks.article_id)"
                    ), {"h": half})
                # A mark whose article is gone (deleted with foreign keys off, which the app's own engine never does) says nothing.
                session.execute(text(
                    f"DELETE FROM article_sample_checks WHERE article_id IN ({marks})"  # noqa: S608  # nosec B608 # ints only
                    " AND NOT EXISTS (SELECT 1 FROM articles a WHERE a.id = article_sample_checks.article_id)"
                ))
                session.commit()
                present = {int(r[0]) for r in session.execute(text(
                    f"SELECT id FROM articles WHERE id IN ({marks})"  # noqa: S608  # nosec B608 # ints only
                ))}
                still = {int(r[0]) for r in session.execute(text(
                    f"SELECT DISTINCT article_id FROM article_sample_checks WHERE article_id IN ({marks})"  # noqa: S608  # nosec B608 # ints only
                ))}
        finally:
            with contextlib.suppress(Exception):
                session.close()
        with self._lock:
            unreached = [aid for aid in ids if aid not in reached]
            if unreached:
                # A stop or an import cut the chunk short: what it did not reach is not a failure, and the next chunk starts there.
                self._after = unreached[0] - 1
            for aid in ids:
                if aid not in reached:
                    continue
                if aid not in present:
                    self._tally["absent"] += 1
                elif aid in still:
                    self._tally["failed"] += 1
                    self._skip.add(aid)
                elif before.get(aid) == after.get(aid):
                    self._tally["confirmed_same"] += 1
                else:
                    self._tally["replaced"] += 1
        return len(ids)

    def _should_stop(self) -> bool:
        return self._stop.is_set() or bool(_import_owns_the_machine())

    def _bump_epoch(self) -> None:
        """``reindex_articles(bump_epoch=False)`` asks its caller to bump the corpus epoch at the start of its run and again at the end."""
        from src.analytics.corpus_epoch import bump_corpus_epoch

        s = self._session()
        try:
            bump_corpus_epoch(s, reason="sample-confirm")
        finally:
            s.close()

    def _run(self) -> None:
        """The thread: one walk, then (under the lock, in the same step that ends the thread) a fresh walk if a start landed meanwhile."""
        clean_exit = False
        try:
            while True:
                self._walk()
                with self._lock:
                    if self._restart:
                        self._restart = False
                        self._stop.clear()
                        self._error = None
                        self._state = "running"
                        self._skip = set()
                        self._after = 0
                        self._tally = dict.fromkeys(self._tally, 0)
                        continue
                    self._running = False
                    clean_exit = True
                    return
        finally:
            if not clean_exit:
                # Only an abnormal exit gets here with the flag still set: after a clean one, a start() may already own a new thread.
                with self._lock:
                    if self._thread is threading.current_thread():
                        self._running = False
                        self._restart = False
                        if self._state == "running":
                            self._state = "error"  # never "running" with no thread behind it

    def _walk(self) -> None:
        self._dirty = False
        try:
            self._bump_epoch()
            while not self._stop.is_set():
                if _import_owns_the_machine():
                    self._stop.wait(_POLL_S)
                    continue
                n = self._one_chunk()
                if n == _YIELDED:
                    self._stop.wait(_POLL_S)
                    continue
                if n == 0:
                    break
            with self._lock:
                finished = not self._stop.is_set()
                if finished and not self._restart:
                    # The walk is over: the request is done, failed articles included (their marks stay; a new start tries them again).
                    s = self._session()
                    try:
                        _set_requested(s, False)
                    finally:
                        s.close()
                if not self._restart:
                    self._state = "idle" if finished else "stopped"
        except Exception as exc:  # noqa: BLE001 - surface the failure; every mark not confirmed stays
            from src.monitoring.engine_text import engine_text

            log_failure(_LOG, "the confirmation of sample-checked articles stopped", exc, level=logging.WARNING)
            with self._lock:
                self._state = "error"
                self._error = engine_text(exc)
                # A start that landed meanwhile still runs (``_run`` decides): its own walk clears the error.
        finally:
            if self._dirty:
                try:
                    self._bump_epoch()
                except Exception as exc:  # noqa: BLE001 - logged; the next pass that bumps it catches up
                    log_failure(_LOG, "could not bump the corpus epoch after the confirmation", exc, level=logging.WARNING)


_WORKER: SampleConfirm | None = None
_WORKER_LOCK = threading.Lock()


def get_sample_confirm() -> SampleConfirm:
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is None:
            _WORKER = SampleConfirm()
        return _WORKER


def resume_if_requested() -> bool:
    """The boot path: resume a confirmation the person started and did not stop. Never raises."""
    try:
        from src.database.session import session_scope

        with session_scope() as s:
            if not requested(s):
                return False
        return get_sample_confirm().start(remember=False)
    except Exception as exc:  # noqa: BLE001 - the marks stay; the person can start it again
        log_failure(_LOG, "could not resume the confirmation of sample-checked articles", exc, level=logging.WARNING)
        return False
