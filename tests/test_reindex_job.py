"""Backend whole-corpus re-index JOB (keyword-engine Phase 1.1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A pausable DB-writer job that drives reindex_all_batch over the whole corpus with a
PERSISTED cursor — so it survives a tab close / app restart and resumes from where it
stopped, instead of the old client loop that restarted from article 0. The re-index is
idempotent (index_article is delete-then-reinsert with exact counter deltas), so a
resumed/repeated run loses NO keyword rows and drifts NO counters (the no-loss proof).
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.analytics.extract import BaselineExtractor
from src.analytics.reindex_job import ReindexJobManager
from src.analytics.store import index_article, reconcile_keyword_counters
from src.database.models import Article, Base, Keyword, KeywordMention, Source
from tests._app_engine import app_sqlite_engine


@pytest.fixture()
def env(tmp_path):
    # A shared in-memory DB (StaticPool) so the worker thread's own session sees the
    # schema + the seeded rows; tests join() the worker before asserting (no race).
    engine = app_sqlite_engine(
        ":memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True, autoflush=False)
    with Session() as s:
        s.add(Source(name="S", domain="x.test", country="fr"))
        s.commit()
    return Session, tmp_path


_BODIES = [
    "The election results show major inflation across the global economy this year.",
    "Climate policy and trade negotiations dominated the diplomatic summit in Europe.",
    "Energy prices and the drought pushed agriculture costs higher across the region.",
    "Vaccine distribution and the pandemic response shaped the public health debate.",
    "Sanctions and the refugee crisis reshaped the security situation near the border.",
]


def _seed(Session, n):
    with Session() as s:
        for i in range(n):
            s.add(
                Article(
                    url=f"https://x.test/{i}",
                    canonical_url=f"https://x.test/{i}",
                    source_id=1,
                    title=f"Story {i}",
                    content=_BODIES[i % len(_BODIES)],
                    hash=f"h{i}",
                    country="fr",
                    language="en",
                    published_at=datetime(2024, 3, 1, tzinfo=UTC),
                    created_at=datetime.now(UTC),
                )
            )
        s.commit()


def _join(mgr, t=10.0):
    if mgr._thread is not None:
        mgr._thread.join(t)


def _new_mgr(tmp):
    return ReindexJobManager(state_path=tmp / "reindex_state.json")


def _snapshot(Session):
    """Per-article (keyword, count) mention rows + per-keyword counters — the data the
    no-loss test compares before/after a re-index."""
    with Session() as s:
        mentions = sorted(
            (m.article_id, kw.normalized_term, m.count)
            for m, kw in s.query(KeywordMention, Keyword).join(
                Keyword, Keyword.id == KeywordMention.keyword_id
            )
        )
        counters = sorted(
            (kw.normalized_term, kw.mention_count, kw.article_count)
            for kw in s.query(Keyword)
        )
    return mentions, counters


def test_reindex_job_runs_to_completion(env):
    Session, tmp = env
    _seed(Session, 5)
    mgr = _new_mgr(tmp)
    st = mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    assert st["state"] == "running" and st["articles_total"] == 5
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "done" and s["articles_done"] == 5
    assert s["tally"]["reindexed"] == 5 and s["tally"].get("failed", 0) == 0
    with Session() as sess:
        # every article got keyword mentions
        indexed = {row[0] for row in sess.query(KeywordMention.article_id).distinct()}
        assert indexed == {a.id for a in sess.query(Article).all()}


def test_reindex_job_is_idempotent_no_data_loss(env):
    """The no-loss proof: re-indexing an already-indexed corpus reproduces the EXACT
    keyword rows + counters (delete-then-reinsert + counter deltas are idempotent)."""
    Session, tmp = env
    _seed(Session, 5)
    ex = BaselineExtractor()
    # Index once via the normal per-article path, then snapshot.
    with Session() as s:
        for a in s.query(Article).all():
            index_article(s, a, extractor=ex, country=a.country)
    before = _snapshot(Session)

    # Run the JOB (force re-index of every article) and snapshot again.
    mgr = _new_mgr(tmp)
    mgr.start(_session_factory=Session, _extractor=ex)
    _join(mgr)
    assert mgr.status()["state"] == "done"
    after = _snapshot(Session)
    assert after == before  # zero rows lost, zero counter drift

    # And the authoritative counter reconciliation reports NO drift.
    with Session() as s:
        rep = reconcile_keyword_counters(s)
    assert rep["drift_repaired"] == 0


def test_reindex_job_pauses_and_resumes_from_cursor(env, monkeypatch):
    """Pause mid-run (one article per batch) → state=paused, partial progress; resume →
    completes the remainder. Proves the persisted-cursor resume (no restart-from-0)."""
    monkeypatch.setattr("src.analytics.reindex_job._BATCH", 1)
    Session, tmp = env
    _seed(Session, 4)
    mgr = _new_mgr(tmp)

    class _PausingExtractor:
        def __init__(self, inner, pause_at):
            self.inner, self.pause_at, self.n, self.name = inner, pause_at, 0, inner.name

        def extract(self, *a, **k):
            self.n += 1
            if self.n == self.pause_at:
                mgr.pause()  # self-pause after the 2nd article's extraction
            return self.inner.extract(*a, **k)

    mgr.start(_session_factory=Session, _extractor=_PausingExtractor(BaselineExtractor(), 2))
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "paused" and 0 < s["articles_done"] < 4
    partial = {row[0] for row in _iter_indexed(Session)}
    assert 0 < len(partial) < 4  # only some articles indexed so far

    mgr.resume()
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "done" and s["articles_done"] == 4
    assert {row[0] for row in _iter_indexed(Session)} == {a.id for a in _all_articles(Session)}


def _iter_indexed(Session):
    with Session() as s:
        return list(s.query(KeywordMention.article_id).distinct())


def _all_articles(Session):
    with Session() as s:
        return s.query(Article).all()


def test_persisted_cursor_survives_an_app_restart(env):
    Session, tmp = env
    _seed(Session, 6)
    ex = BaselineExtractor()
    state = tmp / "reindex_state.json"
    # Manager A: index the first 3, persist an interrupted "running" state at that cursor.
    with Session() as s:
        arts = s.query(Article).order_by(Article.id).all()
        for a in arts[:3]:
            index_article(s, a, extractor=ex, country=a.country)
        cursor = arts[2].id
    a = ReindexJobManager(state_path=state)
    a._total, a._done, a._cursor, a._tally, a._state = 6, 3, cursor, {"reindexed": 3}, "running"
    a._save()
    # Manager B = a fresh process restart: it LOADS the interrupted run as PAUSED.
    b = ReindexJobManager(state_path=state)
    assert b.status()["state"] == "paused" and b.status()["articles_done"] == 3
    b._session_factory = Session
    b._extractor = ex
    b.resume()
    _join(b)
    assert b.status()["state"] == "done" and b.status()["articles_done"] == 6
    with Session() as s:
        indexed = {row[0] for row in s.query(KeywordMention.article_id).distinct()}
        assert indexed == {art.id for art in s.query(Article).all()}
    assert not state.exists()  # the cursor file is cleared on completion


class _OwnedLock:
    """The manager's lock, which also answers whether the calling thread holds it."""

    def __init__(self, inner):
        self._inner = inner
        self._mine = threading.local()

    def __enter__(self):
        self._inner.acquire()
        self._mine.depth = getattr(self._mine, "depth", 0) + 1
        return self

    def __exit__(self, *exc_info):
        self._mine.depth -= 1
        self._inner.release()

    def held_by_this_thread(self) -> bool:
        return getattr(self._mine, "depth", 0) > 0


def test_resume_carries_the_tally_before_the_worker_can_move(env, monkeypatch):
    """Row 843: ``resume()`` started the worker, gave the lock back and only then put the earlier tally in place and saved. The restart test
    above failed once on a loaded macOS runner on that order: the worker (three articles, a few tens of milliseconds) finished first, so the
    carry replaced its counts with the old ones and wrote the state file it had just cleared. The order is forced here without a sleep: when
    ``start()`` returns and the resuming thread no longer holds the lock, nothing holds the worker back and it is let run to its end before
    the carry. When the lock is still held the worker cannot have moved, so there is nothing to force."""
    Session, tmp = env
    _seed(Session, 6)
    ex = BaselineExtractor()
    state = tmp / "reindex_state.json"
    with Session() as s:
        arts = s.query(Article).order_by(Article.id).all()
        for art in arts[:3]:
            index_article(s, art, extractor=ex, country=art.country)
        cursor = arts[2].id
    a = ReindexJobManager(state_path=state)
    a._total, a._done, a._cursor, a._tally, a._state = 6, 3, cursor, {"reindexed": 3}, "running"
    a._save()
    b = ReindexJobManager(state_path=state)
    b._session_factory = Session
    b._extractor = ex
    b._lock = lock = _OwnedLock(b._lock)
    real_start = b.start
    worker_ran_first = []

    def start_then_lose_the_cpu(**kwargs):
        out = real_start(**kwargs)
        if not lock.held_by_this_thread():
            b._thread.join(10.0)
            worker_ran_first.append(not b._thread.is_alive())
        return out

    monkeypatch.setattr(b, "start", start_then_lose_the_cpu)
    b.resume()
    _join(b)
    s = b.status()
    assert s["state"] == "done" and s["articles_done"] == 6
    assert s["tally"]["reindexed"] == 6, ("the worker's counts were replaced by the tally from before the resume", s["tally"], worker_ran_first)
    assert not state.exists(), ("the state file the finished worker cleared was written again", state.read_text(encoding="utf-8"))


def test_prune_after_chains_on_a_complete_pass(env):
    Session, tmp = env
    _seed(Session, 3)
    mgr = _new_mgr(tmp)
    mgr.start(prune_after=True, _session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "done" and s["prune_after"] is True
    assert "pruned" in s["tally"]  # the orphan GC ran at the end (0 on a fresh index)


def test_idle_status_shape_and_bad_resume(env):
    _, tmp = env
    mgr = _new_mgr(tmp)
    s = mgr.status()
    assert s["state"] == "idle" and s["articles_total"] == 0 and s["eta_seconds"] is None
    with pytest.raises(RuntimeError, match="Nothing paused"):
        mgr.resume()


def test_reindex_job_keyword_only_scope(env):
    """Phase 1.2: the job threads scope="keywords" through to reindex_all_batch and
    reports it in status; the run still indexes every article's keywords."""
    Session, tmp = env
    _seed(Session, 3)
    mgr = _new_mgr(tmp)
    st = mgr.start(scope="keywords", _session_factory=Session, _extractor=BaselineExtractor())
    assert st["scope"] == "keywords"
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "done" and s["scope"] == "keywords"
    with Session() as sess:
        indexed = {row[0] for row in sess.query(KeywordMention.article_id).distinct()}
        assert indexed == {a.id for a in sess.query(Article).all()}


# --------------------------------------------------------------------------- #
#  the standalone re-index uses every core, like an import already did
# --------------------------------------------------------------------------- #
def test_the_standalone_reindex_precomputes_in_the_pool_not_on_one_core(tmp_path, monkeypatch):
    """Field report 2026-08-12: "re-index + prune keywords ... 1 cpu thread is too slow".

    It was single-core BY CONSTRUCTION. reindex_articles (the IMPORT path) got the
    parallel precompute on 2026-07-19, for the identical complaint from the restore
    side; reindex_all_batch -- what the Settings "Clean up keywords" job runs -- had no
    ``workers`` parameter at all. So this asserts the PATH the pool reports, not merely
    that the call accepts an argument: a fix that plumbed ``workers`` through to a
    window too small to parallelise, or to an extractor the pool refuses, would pass
    every output-equality test while still running on one core.
    """
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from src.analytics.extract import get_extractor
    from src.analytics.store import reindex_all_batch
    from src.config import cgroup_memory
    from src.database.models import Article, Base, Source

    # The pool is memory-aware (row 416): on a runner with little free memory at that moment it rightly computes serially,
    # which is not what this test is about. Hold the memory figure steady so the path is the code's, not the runner's.
    monkeypatch.setattr(cgroup_memory, "effective_memory", lambda *a, **k: {"available_mb": 64_000.0})
    # The CPU count is the pool's other input (row 444): on a one-core runner all_cores_worker_count() is 1, which is the
    # serial path by design. Hold it at four so the path is the code's at any core count.
    import src.analytics.reindex_parallel as reindex_parallel
    from tests.os_scope import scope_os

    scope_os(monkeypatch, reindex_parallel, cpu_count=lambda: 4)

    engine = app_sqlite_engine(
        ":memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool, future=True
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True, autoflush=False)
    with Session() as s:
        src = Source(name="S", domain="s.test", enabled=True)
        s.add(src)
        s.commit()
        # Comfortably over _MIN_PARALLEL_BATCH (16) -- below it the pool declines by
        # design, which is correct and would make this test prove nothing.
        for i in range(24):
            s.add(Article(source_id=src.id, url=f"https://s.test/{i}", title=f"T{i}",
                          canonical_url=f"https://s.test/{i}",
                          content=f"An article about elections and the economy, number {i}. " * 12,
                          language="en", hash=f"h{i}"))
        s.commit()

    stats: dict = {}
    with Session() as s:
        out = reindex_all_batch(s, extractor=get_extractor("baseline"), limit=300, stats=stats)

    assert out["reindexed"] == 24 and out["failed"] == 0
    by_path = (stats.get("precompute") or {}).get("by_path") or {}
    assert by_path, "the delegated path reported no precompute at all"
    assert "serial" not in by_path, (
        f"the standalone re-index still precomputed on one core: {by_path}"
    )


def test_the_watermark_is_never_stamped_past_work_that_did_not_happen():
    """``last_id`` is a RESUME watermark: stamping ids[-1] for a page that stopped early would skip every article after
    the stop point permanently. Row 1032 gave reindex_all_batch a should_stop (a page is three windows wide now, and a
    pause must not wait out all three) ONLY with the watermark moved back to the end of the last window walked: pinned
    behaviourally by tests/test_reindex_drains_give_the_gate_back.py::
    test_a_stop_ends_a_page_at_a_window_boundary_with_an_honest_watermark, and here in the source."""
    import inspect

    from src.analytics.store import reindex_all_batch

    src = inspect.getsource(reindex_all_batch)
    assert "should_stop=should_stop" in src
    assert 'last_id = ids[walked_ids - 1] if walked_ids > 0 else after_id' in src
    assert '"done": not stopped and' in src


# --------------------------------------------------------------------------- #
#  a paused run is CONTINUED, never silently discarded
# --------------------------------------------------------------------------- #
def _paused_state(tmp, **over):
    """What an interrupted run leaves on disk. Written directly because that is
    exactly what _load_persisted reads at app start."""
    import json

    d = {"cursor": 812345, "total": 1048725, "done": 812345,
         "tally": {"reindexed": 812345, "failed": 0},
         "state": "running", "scope": "keywords", "prune_after": True}
    d.update(over)
    p = tmp / "rx.json"
    p.write_text(json.dumps(d), encoding="utf-8")
    return p


def test_the_button_continues_a_paused_run_instead_of_starting_over(tmp_path, env):
    """Field report 2026-08-12: "I could not resume the keyword reindexing, in
    consequence the sequence has started all over again. Just lost 24h".

    The persistence was never broken -- an interrupted run restores as paused with its
    cursor intact. What lost the day is that ``start()`` defaulted the cursor to 0 and
    the ONLY control on the Settings surface calls ``start()``: the button a user
    reaches for discarded 812,345 articles of progress without a word, while the resume
    lived in the task manager where nobody looked. So the safe behaviour cannot depend
    on finding the right button -- it has to be what the ordinary one does.
    """
    Session, _ = env
    mgr = ReindexJobManager(state_path=_paused_state(tmp_path))
    assert mgr.status()["state"] == "paused" and mgr._cursor == 812345

    # Exactly what POST /api/insights/reindex-job?scope=keywords&prune_after=true does.
    mgr.start(scope="keywords", prune_after=True,
              _session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)
    assert mgr._cursor >= 812345, "the paused run's progress was thrown away"
    assert mgr.status()["tally"]["reindexed"] >= 812345, "and its tally with it"


def test_starting_a_DIFFERENT_run_refuses_rather_than_discarding_the_paused_one(tmp_path, env):
    """A full re-index is not the paused keywords-only one, so continuing it would be
    wrong -- but so is silently destroying a day of work. Refuse, by name, with what it
    would cost, and make starting over something the caller says out loud."""
    Session, _ = env
    mgr = ReindexJobManager(state_path=_paused_state(tmp_path))
    with pytest.raises(RuntimeError) as exc:
        mgr.start(scope="full", _session_factory=Session, _extractor=BaselineExtractor())
    msg = str(exc.value)
    assert "812,345" in msg and "keywords" in msg, f"the refusal must name what is at stake: {msg}"

    # ...and restart=True is the explicit way to discard it.
    mgr.start(scope="full", restart=True, _session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)
    assert mgr.status()["scope"] == "full"


def test_a_finished_or_cancelled_run_is_not_resurrected(tmp_path, env):
    """The twin. Continuing is right for an INTERRUPTED run; a run the operator
    cancelled, or one that completed, must start fresh -- otherwise the fix turns into
    a job that can never be restarted from the beginning."""
    Session, _ = env
    mgr = ReindexJobManager(state_path=_paused_state(tmp_path, state="done"))
    assert mgr._cursor == 0, "a finished run leaves nothing to resume"
    mgr.start(scope="keywords", prune_after=True,
              _session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)
    assert mgr.status()["state"] == "done"

    mgr2 = ReindexJobManager(state_path=_paused_state(tmp_path / "b" if False else tmp_path))
    with mgr2._lock:
        mgr2._state = "cancelled"
    mgr2.start(scope="keywords", prune_after=True,
               _session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr2)
    assert mgr2._done_at_start == 0, "a cancelled run must not be silently continued"


def test_the_speed_is_reported_in_both_units_and_never_fabricated(env, tmp_path):
    """Field ask: "add a keyword average per hour so users can estimate the current
    speed". The job iterates ARTICLES, so that rate is exact; keywords/h is the mention
    rows the run actually wrote over the same window -- a real measurement of the same
    work, never the article rate times an assumed average. Both absent until real."""
    Session, tmp = env
    _seed(Session, 12)
    mgr = _new_mgr(tmp)
    idle = mgr.status()
    assert idle["articles_per_hour"] is None and idle["keywords_per_hour"] is None, (
        "a job that has done nothing must not report a rate"
    )

    mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "done"
    assert s["articles_per_hour"] and s["articles_per_hour"] > 0

    # THE NUMERATOR IS REAL. "> 0" is satisfied by any fabricated number -- a first
    # draft asserted only that, and a mutant computing keywords/h as articles x an
    # assumed 12-per-article passed it. Two assertions close that: the counter equals
    # the mention rows actually in the database, and the reported rate is derived from
    # THAT counter rather than from the article rate.
    with Session() as sess:
        real_rows = sess.query(KeywordMention).count()
    assert s["tally"]["mentions_written"] == real_rows, (
        "the counter must be what reached the database, not an estimate"
    )
    assert s["keywords_per_hour"] and s["keywords_per_hour"] > 0
    ratio = s["keywords_per_hour"] / s["articles_per_hour"]
    expect = real_rows / s["tally"]["reindexed"]
    assert abs(ratio - expect) < 0.05, (
        f"keywords/h is not the measured mentions over the same window: {ratio} vs {expect}"
    )


# --------------------------------------------------------------------------- #
# The corpus epoch: once per RUN, not once per 300-article page (F3)          #
# --------------------------------------------------------------------------- #


class _PausesAfter:
    """An extractor that pauses the job after N articles (the local one in the
    pause/resume test is defined inside it and cannot be reused)."""

    def __init__(self, inner, pause_at, mgr):
        self.inner, self.pause_at, self.mgr, self.n = inner, pause_at, mgr, 0
        self.name = inner.name

    def extract(self, *a, **k):
        self.n += 1
        if self.n == self.pause_at:
            self.mgr.pause()
        return self.inner.extract(*a, **k)


def _epoch_bumps(monkeypatch) -> list[str]:
    """Record every ``bump_corpus_epoch`` reason, keeping the real bump's effect."""
    from src.analytics import corpus_epoch as ce

    reasons: list[str] = []
    real = ce.bump_corpus_epoch

    def _spy(session, *, reason: str = ""):
        reasons.append(reason)
        return real(session, reason=reason)

    monkeypatch.setattr(ce, "bump_corpus_epoch", _spy)
    return reasons


def test_the_epoch_is_bumped_twice_per_run_not_once_per_page(env, monkeypatch):
    """Each bump takes the single-writer gate and commits its own row. At the paged
    loop's 300 articles a page, the field's 1.28 M-article backlog bought ~4,270 gate
    acquisitions for what ``bump_corpus_epoch`` itself calls ONE logical mutation.

    TWO, not one. The start bump invalidates a rollup built before the run; the END
    bump invalidates one snapshotted WHILE it ran -- which per-page bumping used to do
    by accident, and which a start-only bump would silently stop doing. An incremental
    merge across a delete-then-reinsert is the double-count the epoch exists for.
    """
    Session, tmp = env
    _seed(Session, 7)
    reasons = _epoch_bumps(monkeypatch)

    mgr = _new_mgr(tmp)
    monkeypatch.setattr("src.analytics.reindex_job._BATCH", 2)  # 4 pages over 7 articles
    mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)

    assert mgr.status()["state"] == "done"
    assert reasons == ["reindex_job:start", "reindex_job:end"], (
        f"expected one bump at each end of the run, got {reasons}"
    )


def test_the_epoch_still_advances_across_a_run(env, monkeypatch):
    """The point of the bump is that the number CHANGES, so the disposable rollup
    full-rebuilds instead of merging. Fewer bumps may never mean no bump."""
    from src.analytics.corpus_epoch import get_corpus_epoch

    Session, tmp = env
    _seed(Session, 4)
    with Session() as s:
        before = get_corpus_epoch(s)

    mgr = _new_mgr(tmp)
    mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)

    with Session() as s:
        assert get_corpus_epoch(s) > before


def test_a_paused_run_still_bumps_at_the_end(env, monkeypatch):
    """Every article a paused run DID re-index is committed and rewritten, so a rollup
    snapshotted mid-run must be invalidated whatever ended the run."""
    Session, tmp = env
    _seed(Session, 6)
    reasons = _epoch_bumps(monkeypatch)

    mgr = _new_mgr(tmp)
    monkeypatch.setattr("src.analytics.reindex_job._BATCH", 1)
    mgr.start(_session_factory=Session, _extractor=_PausesAfter(BaselineExtractor(), 2, mgr))
    _join(mgr)

    assert mgr.status()["state"] in ("paused", "cancelled", "done")
    assert reasons[0] == "reindex_job:start"
    assert reasons[-1] == "reindex_job:end"
    assert len(reasons) == 2


def test_a_pool_timeout_is_classified_where_it_happens_not_read_back_from_the_words(env, monkeypatch):
    """The record keeps a driver's error by class only, so the release run (row 5's auto-resume) cannot find "QueuePool limit" in
    it. The job says it was the pool timing out in a field of its own; this drives the REAL error path, not a faked status."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from src.analytics import store

    Session, tmp = env
    _seed(Session, 3)

    def boom(*a, **k):
        raise PoolTimeout("QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 30.00")

    monkeypatch.setattr(store, "reindex_all_batch", boom)
    mgr = _new_mgr(tmp)
    mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr)
    st = mgr.status()
    assert st["state"] == "error" and st["pool_timeout"] is True
    assert "QueuePool" not in (st["error"] or ""), "the driver's words are not kept"

    def other(*a, **k):
        raise ValueError("an ordinary failure")

    monkeypatch.setattr(store, "reindex_all_batch", other)
    mgr2 = _new_mgr(tmp)
    mgr2.start(_session_factory=Session, _extractor=BaselineExtractor())
    _join(mgr2)
    assert mgr2.status()["state"] == "error" and mgr2.status()["pool_timeout"] is False


class _ThreadThatCannotStart(threading.Thread):
    """What the interpreter answers when the process is out of threads: ``start()`` raises and nothing runs."""

    def start(self):
        raise RuntimeError("can't start new thread")


def _no_new_thread(monkeypatch):
    """The job module's own ``threading`` name, and nothing wider: every other thread in the process starts as usual."""
    import types

    from src.analytics import reindex_job

    monkeypatch.setattr(
        reindex_job, "threading", types.SimpleNamespace(Thread=_ThreadThatCannotStart, RLock=threading.RLock, Event=threading.Event)
    )


def test_a_worker_that_cannot_start_leaves_no_running_job_behind(env, monkeypatch):
    """Row 849: ``start()`` set the state to "running", saved it, and then started the worker. When the thread could not start, the failure
    reached the caller but the job went on saying "running" with nothing running, and the state file said so too. The start is taken back:
    the job is what it was before (here: never started, no state file), and the next start runs."""
    Session, tmp = env
    _seed(Session, 4)
    mgr = _new_mgr(tmp)
    with monkeypatch.context() as m:
        _no_new_thread(m)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    s = mgr.status()
    assert s["state"] == "idle" and s["running"] is False, ("the job says it is running and no worker exists", s)
    assert not (tmp / "reindex_state.json").exists(), "the state file records a run that never began"
    st = mgr.start(_session_factory=Session, _extractor=BaselineExtractor())
    assert st["state"] == "running"
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "done" and s["tally"]["reindexed"] == 4


def test_a_resume_whose_worker_cannot_start_keeps_the_paused_run(tmp_path, env, monkeypatch):
    """Row 849, the costly half: a paused run whose resume could not start its worker was left "running". ``resume()`` then refused it
    ("Nothing paused to resume") and the ordinary button, which continues a paused run, no longer saw one and began again at article 0.
    The run stays paused with its cursor, its counts and its state file, and both ways of continuing it still do."""
    import json

    Session, _ = env
    _seed(Session, 6)
    ex = BaselineExtractor()
    with Session() as s:
        arts = s.query(Article).order_by(Article.id).all()
        for art in arts[:3]:
            index_article(s, art, extractor=ex, country=art.country)
        cursor = arts[2].id
    state = _paused_state(tmp_path, cursor=cursor, total=6, done=3, tally={"reindexed": 3}, state="paused", scope="full", prune_after=False)
    before = json.loads(state.read_text(encoding="utf-8"))
    mgr = ReindexJobManager(state_path=state)
    mgr._session_factory, mgr._extractor = Session, ex
    with monkeypatch.context() as m:
        _no_new_thread(m)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            mgr.resume()
        with pytest.raises(RuntimeError, match="can't start new thread"):
            mgr.start(_session_factory=Session, _extractor=ex)
    s = mgr.status()
    assert s["state"] == "paused" and s["running"] is False, s
    assert (s["articles_done"], s["articles_total"], s["tally"]) == (3, 6, {"reindexed": 3}), s
    assert mgr._cursor == cursor
    assert json.loads(state.read_text(encoding="utf-8")) == before, "the state file no longer describes the paused run"
    # The ordinary button continues it from the cursor (never from article 0), as it did before the failed attempts.
    mgr.start(_session_factory=Session, _extractor=ex)
    _join(mgr)
    s = mgr.status()
    assert s["state"] == "done" and s["articles_done"] == 6 and s["tally"]["reindexed"] == 6, s


def test_everything_start_writes_is_put_back_when_the_worker_cannot_start():
    """Row 849: the snapshot names its fields one by one, so a field ``start()`` begins to write later could be left out of it and stay
    changed after a failed start. Read from the parser: what ``start()`` assigns on the manager, what ``_before_start`` keeps and what
    ``_put_back`` writes are the same set, and the last two are in the same order."""
    import ast
    from pathlib import Path

    from tests.js_source_helper import python_function_source

    src = (Path(__file__).resolve().parent.parent / "src" / "analytics" / "reindex_job.py").read_text(encoding="utf-8")

    def fields(name, ctx):
        tree = ast.parse(python_function_source(src, name))
        found = [
            (n.lineno, n.col_offset, n.attr)
            for n in ast.walk(tree)
            if isinstance(n, ast.Attribute) and isinstance(n.ctx, ctx) and isinstance(n.value, ast.Name) and n.value.id == "self"
        ]
        return [attr for _, _, attr in sorted(found)]

    written = set(fields("start", ast.Store))
    kept, put_back = fields("_before_start", ast.Load), fields("_put_back", ast.Store)
    assert len(written) >= 16 and "_state" in written and "_thread" in written, written
    assert set(kept) == written, ("start() writes a field the snapshot does not keep, or the reverse", written ^ set(kept))
    assert put_back == kept, "what is put back is not what was kept, field for field"
