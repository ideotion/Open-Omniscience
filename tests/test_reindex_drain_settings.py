"""The backlog drain runs like the import, and says what it spends (F3).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE THREE THINGS THIS PINS, from finding F3 of
``docs/audit/15_FIELD_INSTANCE_SLOWNESS_2026-09-21.md``:

1. **The settings.** Identical work -- the same ``index_article`` over the same articles
   -- ran at ONE COMMIT PER ARTICLE through this entry point and at 200 inside an
   import, for no reason but which caller reached it. Ruling R21 (maintainer 2026-09-22)
   lets the drain use the import's settings whenever the collector is idle. "Idle" is
   the strict reading: the scheduler LOOP is not alive. A live loop can start a pass
   between two articles, and a wide batch holds the single-writer gate across its whole
   commit -- so a reading of "no pass active right now" would hand the gate away for
   minutes to a collector that was about to want it.

2. **The instrumentation.** ``reindex_articles`` has computed the load / precompute /
   apply split since 2026-07-29 as an out-parameter, and this caller never asked for it.
   The one job that runs for days was the one job running blind. It is published LIVE,
   because a measurement that only arrives in the final result is worthless while the
   operator is deciding whether to keep waiting.

3. **The epoch.** ``bump_corpus_epoch`` takes the single-writer gate and commits, and
   its own docstring says to call it once per logical mutation, "never in a per-row
   loop". A drain over N import batches is ONE mutation of the derived rows.

No database is built here. Every test drives ``_reindex_resume_worker`` against fakes,
because what is under test is the CALLER's arithmetic and its choices -- which the real
re-index would hide behind hours of work.
"""

from __future__ import annotations

import threading

import pytest

from src.api import backup_v2 as bv2
from src.database import corpus_lease as _cl
from src.scheduler import storage_guard as sg
from tests.stand_aside_helpers import engage, engaged_guard, healthy, healthy_guard, install
from tests.wallclock_helpers import HANG_GUARD_S, wait_until

_REAL_LEASE = _cl.corpus_lease  # the fixture below replaces the module's; the lease test puts this one back


class _Ctx:
    """The JobContext surface the worker uses, with the published values kept."""

    def __init__(self, *, stopping: bool = False) -> None:
        self.stopping = stopping
        self.progress: list[dict] = []
        self.metrics: dict | None = None
        self.metrics_history: list[dict | None] = []

    def set_progress(self, **kw) -> None:
        self.progress.append(kw)

    def set_metrics(self, metrics) -> None:
        self.metrics = metrics
        self.metrics_history.append(metrics)


@pytest.fixture
def drain(monkeypatch):
    """Wire the worker to fakes and hand back the knobs + the recorded calls."""
    rec: dict = {
        "calls": [], "bumps": [], "backlog_reads": 0,
        # R22: the deferral marker's lifecycle, which the worker owns for the whole run.
        "deferrals": [], "finishes": [],
        # What each finish_deferral call was handed, and every corpus lease taken.
        "finish_kw": [], "leases": [],
        # The epoch bumps already made when each reconcile started.
        "bumps_at_finish": [],
    }
    state = {
        "batches": [{"batch_id": 7, "articles": 4}, {"batch_id": 9, "articles": 6}],
        "scheduler_running": False,
        "exclusive": False,
        # What OO_REINDEX_COMMIT_BATCH resolves to -- 1 unless the operator set it.
        "env_commit_batch": 1,
        # R22: whether the durable deferral marker can be written at all.
        "deferral_can_open": True,
        # A marker an EARLIER run left open (a drain that yielded to an import).
        "marker_open": False,
        "stats": {
            "articles": 2,
            "wall_s": 10.0,
            "load_s": 1.0,
            "precompute_s": 2.0,
            "apply_s": 6.5,
            "apply_index_s": 4.0,
            "apply_commit_s": 2.0,
            "mentions_written": 20,
            "precompute": {"by_path": {"pool": 1}},
        },
    }

    def _backlog():
        rec["backlog_reads"] += 1
        return {
            "available": True,
            "articles_pending": sum(b["articles"] for b in state["batches"]),
            "batches": list(state["batches"]),
        }

    def _reindex(batch_id, *, commit_batch=None, stats=None, bump_epoch=True,
                 progress_cb=None, should_stop=None, **extra):
        # ``**extra`` so a knob the worker starts passing is RECORDED rather than
        # raising a TypeError that reads as a broken fake.
        rec["calls"].append(
            {
                "batch_id": batch_id,
                "commit_batch": commit_batch,
                "bump_epoch": bump_epoch,
                "extra": dict(extra),
            }
        )
        if stats is not None and state["stats"] is not None:
            stats.update(state["stats"])
        if progress_cb is not None:
            progress_cb(2, 2)
        return {"reindexed": state.get("reindexed", 2), "failed": 0}

    class _Sched:
        def is_running(self):
            # A LIST means "one answer per read", which is how a drain that starts busy
            # and becomes exclusive (or the reverse) is expressed: `idle` is re-read per
            # batch precisely because the operator may go online while it runs.
            running = state["scheduler_running"]
            if isinstance(running, list):
                return running.pop(0) if running else False
            return running

    import contextlib

    monkeypatch.setattr("src.backup.merge.reindex_backlog", _backlog)
    monkeypatch.setattr("src.backup.merge.reindex_imported_articles", _reindex)
    monkeypatch.setattr("src.backup.merge.import_reindex_commit_batch", lambda: 200)
    # The knobs the tests read in their defaults, whatever the runner's environment says.
    for _var in (
        "OO_REINDEX_WORKERS", "OO_REINDEX_HOLD_TARGET_S", "OO_REINDEX_COLLECTING_HOLD_TARGET_S",
        "OO_REINDEX_OWNED_HOLD_TARGET_S", "OO_IMPORT_REINDEX_COMMIT_BATCH",
    ):
        monkeypatch.delenv(_var, raising=False)
    # A fixed core count, so a test reads the same on a 2-core runner and a 64-core box.
    monkeypatch.setattr("src.analytics.reindex_parallel.all_cores_worker_count", lambda: 8)
    monkeypatch.setattr(
        "src.backup.merge.default_reindex_commit_batch",
        lambda: int(state["env_commit_batch"]),
    )
    monkeypatch.setattr("src.scheduler.runner.get_scheduler", lambda: _Sched())
    monkeypatch.setattr(bv2, "exclusive_window_open", lambda: state["exclusive"])
    def _lease(name, *_a, **_k):
        rec["leases"].append(name)
        return contextlib.nullcontext()

    monkeypatch.setattr("src.database.corpus_lease.corpus_lease", _lease)
    monkeypatch.setattr(
        "src.database.session.session_scope", lambda *_a, **_k: contextlib.nullcontext(object())
    )
    monkeypatch.setattr(
        "src.analytics.corpus_epoch.bump_corpus_epoch",
        lambda _s, *, reason="": rec["bumps"].append(reason) or 1,
    )

    def _open(_s, *, reason="", now=None):
        if not state["deferral_can_open"]:
            raise RuntimeError("marker unavailable")
        rec["deferrals"].append(reason)
        return "2026-09-23T00:00:00+00:00"

    def _finish(_s, **kw):
        rec["finishes"].append(True)
        rec["bumps_at_finish"].append(list(rec["bumps"]))
        rec["finish_kw"].append(kw)
        return {"reconciled": True, "closed": True, "complete": True}

    monkeypatch.setattr("src.analytics.counter_deferral.open_deferral", _open)
    monkeypatch.setattr(
        "src.analytics.counter_deferral.is_deferral_open", lambda _s: bool(state["marker_open"])
    )
    monkeypatch.setattr("src.analytics.store.finish_deferral", _finish)
    return state, rec


# --------------------------------------------------------------------------- #
# 1. The settings                                                             #
# --------------------------------------------------------------------------- #


def test_an_idle_collector_gets_the_imports_wide_commit_batch(drain):
    state, rec = drain
    state["scheduler_running"] = False

    out = bv2._reindex_resume_worker(_Ctx())

    # Row 446: with nothing else writing, the owned width (500, the precompute window), under the owned 30 s hold target.
    assert [c["commit_batch"] for c in rec["calls"]] == [500, 500]
    assert [b["exclusive_settings"] for b in out["batches"]] == [True, True]


def test_a_live_collector_gets_the_wide_width_under_the_short_hold_target(drain, monkeypatch):
    """R724 (amending R21 for this drain): a running collector no longer means one commit per
    article. The batch takes the import's width, bounded by the 2 s collecting target, and the
    collector still wins the gate the way every queued writer does, after 1 s."""
    state, rec = drain
    state["scheduler_running"] = True
    monkeypatch.delenv("OO_REINDEX_HOLD_TARGET_S", raising=False)
    monkeypatch.delenv("OO_REINDEX_COLLECTING_HOLD_TARGET_S", raising=False)
    waiters = {"n": 0}
    monkeypatch.setattr("src.database.writer.write_gate_waiters", lambda: waiters["n"])

    ctx = _Ctx()
    out = bv2._reindex_resume_worker(ctx)

    assert [c["commit_batch"] for c in rec["calls"]] == [200, 200]
    assert [b["exclusive_settings"] for b in out["batches"]] == [False, False]
    assert ctx.metrics["hold_target_seen"] == [2.0]
    policy = rec["calls"][0]["extra"]["should_flush"]
    assert policy(3, 1.9) is False and policy(3, 2.0) is True, "the collecting target, two seconds"
    waiters["n"] = 1
    assert policy(3, 0.9) is False and policy(3, 1.0) is True, "a queued writer still ends it after 1 s"


def test_a_collecting_target_of_zero_is_the_old_one_article_rule(drain, monkeypatch):
    state, rec = drain
    state["scheduler_running"] = True
    monkeypatch.setenv("OO_REINDEX_COLLECTING_HOLD_TARGET_S", "0")

    bv2._reindex_resume_worker(_Ctx())

    assert [c["commit_batch"] for c in rec["calls"]] == [1, 1]
    assert [c["extra"]["should_flush"] for c in rec["calls"]] == [None, None]


def test_the_collecting_target_never_exceeds_the_general_one(monkeypatch):
    from src.backup import merge as M

    monkeypatch.setenv("OO_REINDEX_HOLD_TARGET_S", "1.5")
    monkeypatch.setenv("OO_REINDEX_COLLECTING_HOLD_TARGET_S", "5")
    assert M.reindex_collecting_hold_target_s() == 1.5
    monkeypatch.setenv("OO_REINDEX_HOLD_TARGET_S", "0")
    assert M.reindex_collecting_hold_target_s() == 0.0, "count-only in general is count-only while collecting"
    monkeypatch.delenv("OO_REINDEX_HOLD_TARGET_S")
    for raw, want in (("", 2.0), ("junk", 2.0), ("-1", 2.0), ("nan", 2.0), ("0.5", 0.5), ("-0", 0.0)):
        monkeypatch.setenv("OO_REINDEX_COLLECTING_HOLD_TARGET_S", raw)
        assert M.reindex_collecting_hold_target_s() == want, raw


def test_the_reported_width_is_the_env_var_not_an_assumed_default(drain):
    """THE FABRICATION THIS AVOIDS: the audit's own operator step sets
    ``OO_REINDEX_COMMIT_BATCH=200``, so a reporter that assumed the default's default
    would publish "1" for a run that committed in batches of 200 -- a made-up number
    inside a measurement. The width is RESOLVED and passed explicitly."""
    state, rec = drain
    state["scheduler_running"] = True
    state["env_commit_batch"] = 200

    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)

    assert [c["commit_batch"] for c in rec["calls"]] == [200, 200]
    assert ctx.metrics["commit_batch_seen"] == [200]
    # ...and it is still the SHARED path: the settings are the operator's, not ours.
    assert ctx.metrics["shared_articles"] == 4
    assert ctx.metrics["exclusive_articles"] == 0


def _goes_online_after_the_first_read(monkeypatch) -> None:
    """The operator turns collection on mid-drain: idle for the first read, live after."""
    seen = {"n": 0}

    class _Flipping:
        def is_running(self):
            seen["n"] += 1
            return seen["n"] > 1

    monkeypatch.setattr("src.scheduler.runner.get_scheduler", lambda: _Flipping())


def test_the_settings_are_re_read_per_batch(drain, monkeypatch):
    """A drain measured in days must follow the machine it is actually on: an operator
    who goes online mid-run gets the conservative default from the next batch."""
    state, rec = drain
    _goes_online_after_the_first_read(monkeypatch)
    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)
    assert [c["extra"]["workers"] for c in rec["calls"]] == [8, None]
    assert ctx.metrics["hold_target_seen"] == [2.0, 30.0], "row 446: the idle batch publishes the owned target in force"


def test_an_unreadable_scheduler_is_never_idle(drain, monkeypatch):
    """Unknown ownership is never assumed ownership -- the same direction
    ``owns_the_machine`` fails in."""
    state, rec = drain

    def _boom():
        raise RuntimeError("no scheduler here")

    monkeypatch.setattr("src.scheduler.runner.get_scheduler", _boom)
    out = bv2._reindex_resume_worker(_Ctx())
    assert [b["exclusive_settings"] for b in out["batches"]] == [False, False]
    assert [c["extra"]["workers"] for c in rec["calls"]] == [None, None]


def test_an_idle_collector_gets_every_core_and_a_live_one_the_default(drain, monkeypatch):
    """R723 (amending R21 for this drain): the worker count was left alone while it was an open
    A/B question; the field's live re-index rate answered it. Idle gets every core, as the
    restore's own re-index does when it owns the machine; a running collector gets the default
    (``None``). The count that RAN is published, resolved through ``OO_REINDEX_WORKERS`` first."""
    state, rec = drain
    state["scheduler_running"] = [False, True]
    monkeypatch.delenv("OO_REINDEX_WORKERS", raising=False)

    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)

    assert [c["extra"]["workers"] for c in rec["calls"]] == [8, None]
    from src.analytics.reindex_parallel import worker_count

    assert ctx.metrics["workers_seen"] == sorted({8, worker_count(None)})
    assert [set(c["extra"]) for c in rec["calls"]] == [
        {"defer_counters", "should_flush", "workers"},
        {"defer_counters", "should_flush", "workers"},
    ]


# --------------------------------------------------------------------------- #
# 2. The published split                                                      #
# --------------------------------------------------------------------------- #


def test_the_phase_split_is_published_live_and_accumulates(drain):
    state, rec = drain
    ctx = _Ctx()

    out = bv2._reindex_resume_worker(ctx)

    assert len(ctx.metrics_history) == 2, "one publish per finished batch"
    first, second = ctx.metrics_history
    assert first["articles"] == 2 and second["articles"] == 4
    assert second["apply_s"] == pytest.approx(13.0)
    assert second["apply_index_s"] == pytest.approx(8.0)
    assert second["apply_commit_s"] == pytest.approx(4.0)
    assert second["mentions_written"] == 40
    # ...and banked in the result, so a finished run is still readable.
    assert out["stats"] == second


def test_the_split_names_which_settings_produced_the_seconds(drain, monkeypatch):
    """The same apply_s means different things at commit batch 1 and at 200, and that
    comparison is the entire point of letting the drain use the import's settings."""
    state, rec = drain
    _goes_online_after_the_first_read(monkeypatch)
    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)

    assert ctx.metrics["exclusive_articles"] == 2
    assert ctx.metrics["shared_articles"] == 2
    # Since R724 both regimes took the import's width; row 446 widens the idle one to the precompute window under 30 s.
    assert ctx.metrics["commit_batch_seen"] == [200, 500]
    assert ctx.metrics["hold_target_seen"] == [2.0, 30.0]
    assert ctx.metrics["workers_seen"][-1] == 8


def test_the_rate_is_computed_from_the_accumulated_totals(drain):
    """Not an average of per-batch rates, which would weight a tiny batch like a huge
    one: 8 articles across 4.0 s of wall clock is 2.0 a second."""
    state, rec = drain
    state["stats"] = {"articles": 4, "wall_s": 2.0}
    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)
    assert ctx.metrics["articles"] == 8
    assert ctx.metrics["wall_s"] == pytest.approx(4.0)
    assert ctx.metrics["articles_per_second"] == pytest.approx(2.0)


def test_a_rate_is_never_fabricated_from_a_zero_clock(drain):
    """Both sides of the division must be real -- never an infinity, never a 0.0 that
    reads as "stalled"."""
    state, rec = drain
    state["stats"] = {"articles": 4, "wall_s": 0.0}
    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)
    assert ctx.metrics["articles"] == 8
    assert ctx.metrics["articles_per_second"] is None


def test_no_measurement_is_never_a_zeroed_split(drain):
    """A batch whose articles were all already re-indexed returns before
    ``reindex_articles`` runs, so it has genuinely nothing to report. Zeros would put a
    fabricated sample in the mean and read as "instant"."""
    state, rec = drain
    state["stats"] = None
    ctx = _Ctx()
    out = bv2._reindex_resume_worker(ctx)
    assert ctx.metrics is None
    assert out["stats"] is None


def test_the_precompute_path_is_carried_so_a_silent_fallback_shows(drain):
    """"pool" versus "serial" is the difference between every core and one."""
    state, rec = drain
    state["stats"] = dict(state["stats"], precompute={"by_path": {"serial": 2}})
    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)
    assert ctx.metrics["precompute_by_path"] == {"serial": 4}


# --------------------------------------------------------------------------- #
# 3. The epoch                                                                #
# --------------------------------------------------------------------------- #


def test_the_epoch_is_bumped_once_per_run_not_once_per_batch(drain):
    state, rec = drain
    state["scheduler_running"] = True  # the counters are maintained per article: no sweep
    bv2._reindex_resume_worker(_Ctx())

    assert all(c["bump_epoch"] is False for c in rec["calls"]), "the batches must not bump"
    assert rec["bumps"] == ["reindex-resume:start", "reindex-resume:end"]


def test_the_closing_bump_lands_before_the_whole_corpus_sweep_and_again_after_it(drain):
    """A run killed inside the sweep (minutes on a large corpus) must already have bumped: the
    next run finds no batch left, walks none and would never bump, so a rollup built from the
    middle of this run would keep the old numbers of rows changed in place. The second bump
    covers the counters the sweep changed, which the rollup's keyword table copies."""
    state, rec = drain
    state["scheduler_running"] = False  # deferred counters: the run ends with the sweep

    bv2._reindex_resume_worker(_Ctx())

    assert rec["finishes"] == [True]
    assert rec["bumps_at_finish"] == [["reindex-resume:start", "reindex-resume:end"]]
    assert rec["bumps"] == [
        "reindex-resume:start", "reindex-resume:end", "reindex-resume:reconciled",
    ]


def test_a_run_killed_inside_the_sweep_has_already_bumped(drain, monkeypatch):
    state, rec = drain
    state["scheduler_running"] = False

    class _Killed(BaseException):
        pass

    def _dies(_s, **kw):
        rec["bumps_at_finish"].append(list(rec["bumps"]))
        raise _Killed

    monkeypatch.setattr("src.analytics.store.finish_deferral", _dies)
    with pytest.raises(_Killed):
        bv2._reindex_resume_worker(_Ctx())
    assert rec["bumps_at_finish"] == [["reindex-resume:start", "reindex-resume:end"]]
    assert rec["bumps"] == ["reindex-resume:start", "reindex-resume:end"]


def test_the_closing_bump_lands_even_when_the_run_is_cancelled(drain):
    """A cancel still leaves every finished article's changed rows rewritten, so a rollup
    snapshotted mid-run must be invalidated whatever ended the run."""
    state, rec = drain

    class _StopsAfterOne(_Ctx):
        @property
        def stopping(self):  # type: ignore[override]
            return len(rec["calls"]) >= 1

        @stopping.setter
        def stopping(self, _v):
            pass

    state["scheduler_running"] = True
    out = bv2._reindex_resume_worker(_StopsAfterOne())
    assert out["stopped"] is True
    assert len(rec["calls"]) == 1
    assert rec["bumps"] == ["reindex-resume:start", "reindex-resume:end"]


def test_a_resumed_run_whose_articles_were_all_finished_still_ends_with_its_bump(drain):
    """The run that was killed finished every article but never bumped: this one walks the
    batches, re-indexes nothing (the stats say so) and must still end with the bump, because
    rows changed in place since a rollup was built from the middle of that run are only
    invalidated by an epoch change."""
    state, rec = drain
    state["scheduler_running"] = True
    state["stats"] = None
    state["reindexed"] = 0  # the fake re-index finds every article already done
    out = bv2._reindex_resume_worker(_Ctx())
    assert out["articles_reindexed"] == 0, "precondition: this run re-indexed nothing"
    assert rec["bumps"] == ["reindex-resume:start", "reindex-resume:end"]


def test_a_run_with_no_batch_that_closes_an_earlier_sweep_bumps_for_it(drain):
    """A resumed drain with nothing pending can still close a sweep an earlier run left open
    (killed inside it, or stopped for an import). The counters that sweep changed are copied
    into the rollup's keyword table, so a rollup built since is stale until an epoch change."""
    state, rec = drain
    state["batches"] = []
    state["scheduler_running"] = True
    state["marker_open"] = True
    out = bv2._reindex_resume_worker(_Ctx())
    assert rec["finishes"] == [True] and out["counter_reconcile"]["left_by_an_earlier_run"] is True
    assert rec["bumps"] == ["reindex-resume:reconciled"]


def test_a_run_with_no_batch_and_no_open_sweep_bumps_nothing(drain):
    state, rec = drain
    state["batches"] = []
    state["scheduler_running"] = True
    bv2._reindex_resume_worker(_Ctx())
    assert rec["bumps"] == [] and rec["finishes"] == []


def test_a_run_that_reindexed_nothing_does_not_bump_at_the_end(drain):
    state, rec = drain
    state["batches"] = []
    bv2._reindex_resume_worker(_Ctx())
    assert rec["bumps"] == []


def test_a_failing_epoch_bump_never_breaks_the_drain(drain, monkeypatch):
    """A cache-coordination write may never break, or mask, the work it rides."""
    state, rec = drain

    def _boom(_s, *, reason=""):
        raise RuntimeError("gate unavailable")

    monkeypatch.setattr("src.analytics.corpus_epoch.bump_corpus_epoch", _boom)
    out = bv2._reindex_resume_worker(_Ctx())
    assert out["articles_reindexed"] == 4


# --------------------------------------------------------------------------- #
# 4. R22 — the counters are deferred for the RUN, and the disclosure is lifted  #
#    by the run's own reconcile                                                 #
# --------------------------------------------------------------------------- #


def test_the_marker_opens_once_for_the_run_not_once_per_batch(drain):
    """THE COST GUARD. Per-batch ownership would make every batch reconcile the whole
    corpus at its own end -- two batches here, ten on a real backlog, each a GROUP BY
    over 11 M keywords. That is slower than never deferring, which would make the
    optimisation a pessimisation nobody measured."""
    state, rec = drain
    state["scheduler_running"] = False

    out = bv2._reindex_resume_worker(_Ctx())

    assert rec["deferrals"] == ["reindex-resume"], "opened exactly once for the run"
    assert rec["finishes"] == [True], "and reconciled exactly once, at the end"
    assert [c["extra"]["defer_counters"] for c in rec["calls"]] == [True, True]
    assert [b["counters_deferred"] for b in out["batches"]] == [True, True]
    assert out["counter_reconcile"]["closed"] is True


def test_a_live_collector_never_defers_the_counters(drain):
    """Deferral rides the same exclusivity signal as the commit width. A run that never
    gets the machine must not publish an `estimated` it did not earn."""
    state, rec = drain
    state["scheduler_running"] = True

    out = bv2._reindex_resume_worker(_Ctx())

    assert rec["deferrals"] == [] and rec["finishes"] == []
    assert [c["extra"]["defer_counters"] for c in rec["calls"]] == [False, False]
    assert [b["counters_deferred"] for b in out["batches"]] == [False, False]
    assert "counter_reconcile" not in out


def test_the_marker_opens_lazily_at_the_first_exclusive_batch(drain):
    """`idle` is re-read per batch because the operator may go online mid-run. A drain
    that starts busy and becomes exclusive defers from that batch on, and the marker
    opens THERE -- never at the top, where a run that turns out to never get the machine
    would have published an `estimated` it did not earn."""
    state, rec = drain
    state["scheduler_running"] = [True, False]  # busy for batch 1, idle for batch 2

    out = bv2._reindex_resume_worker(_Ctx())

    assert [c["extra"]["defer_counters"] for c in rec["calls"]] == [False, True]
    assert rec["deferrals"] == ["reindex-resume"], "opened at the first exclusive batch"
    assert rec["finishes"] == [True]
    assert [b["counters_deferred"] for b in out["batches"]] == [False, True]


def test_a_run_that_goes_busy_keeps_the_disclosure_until_its_own_reconcile(drain):
    """The mirror case, and the one where getting it wrong is dishonest rather than
    slow: batch 1 deferred, so its counters ARE drifted. Batch 2 going back to inline
    maintenance must not lift the disclosure early -- only the run's reconcile may."""
    state, rec = drain
    state["scheduler_running"] = [False, True]  # exclusive for batch 1, busy for batch 2

    out = bv2._reindex_resume_worker(_Ctx())

    assert [c["extra"]["defer_counters"] for c in rec["calls"]] == [True, False]
    assert rec["deferrals"] == ["reindex-resume"], "still only opened once"
    assert rec["finishes"] == [True], "and still reconciled once, at the end of the run"
    assert [b["counters_deferred"] for b in out["batches"]] == [True, False], (
        "each batch publishes the regime that produced its numbers"
    )
    assert out["counter_reconcile"]["closed"] is True, (
        "and the run's OWN reconcile is what lifts the disclosure, at the end"
    )


def test_a_marker_that_cannot_open_declines_the_deferral_rather_than_hiding_it(drain):
    """No marker, no deferral. Losing the speed-up is a cost we may pay; losing the
    disclosure is not ours to trade away."""
    state, rec = drain
    state["scheduler_running"] = False
    state["deferral_can_open"] = False

    out = bv2._reindex_resume_worker(_Ctx())

    assert [c["extra"]["defer_counters"] for c in rec["calls"]] == [False, False]
    assert rec["finishes"] == [], "nothing to reconcile if nothing was deferred"
    assert [b["counters_deferred"] for b in out["batches"]] == [False, False]


def test_an_interrupted_drain_still_reconciles_what_it_stopped_maintaining(drain):
    """A cancel does not un-commit the articles already re-indexed, so the counters the
    drain stopped maintaining are drifted whether or not it finished. The reconcile sits
    in a `finally` for exactly that reason -- without it, a cancelled drain would leave
    a corpus whose counters are wrong and whose marker says so forever."""
    state, rec = drain
    state["scheduler_running"] = False

    class _StopAfterFirstBatch(_Ctx):
        """`stopping` flips once the first batch has actually been re-indexed, so the
        top-of-loop check breaks the run with one batch's work committed."""

        def __init__(self, recorded):
            super().__init__()
            self._recorded = recorded

        @property
        def stopping(self):  # type: ignore[override]
            return len(self._recorded["calls"]) >= 1

        @stopping.setter
        def stopping(self, _value):  # the base __init__ assigns it; ignore that
            pass

    out = bv2._reindex_resume_worker(_StopAfterFirstBatch(rec))

    assert out["stopped"] is True
    assert len(rec["calls"]) == 1, "precondition: exactly one batch ran before the stop"
    assert rec["calls"][0]["extra"]["defer_counters"] is True
    assert rec["finishes"] == [True], "the cancelled run still reconciled its own drift"
    assert out["counter_reconcile"]["closed"] is True


# --------------------------------------------------------------------------- #
# 5. The closing sweep never runs beside an import (2026-09-27)               #
# --------------------------------------------------------------------------- #


def _window_opens_after_the_first_batch(monkeypatch, rec) -> None:
    """An import claims the machine once one batch has been re-indexed: batch 1 runs with
    the exclusive settings, and the drain yields at the top of batch 2."""
    monkeypatch.setattr(bv2, "exclusive_window_open", lambda: len(rec["calls"]) >= 1)


def test_a_drain_that_yields_to_an_import_leaves_the_sweep_to_the_next_run(drain, monkeypatch):
    """THE REGRESSION. On a yield, the finally ran the whole-corpus reconcile on the live
    file while the import snapshotted, merged and swapped it -- and a sweep straddling the
    swap closed the marker in the new file over counters it never reconciled (reproduced:
    27,143 keywords drifted, read as exact). The marker must stay open instead, and the
    result must say why no reconcile ran."""
    state, rec = drain
    _window_opens_after_the_first_batch(monkeypatch, rec)

    out = bv2._reindex_resume_worker(_Ctx())

    assert out["paused_for_import"] is True
    assert rec["calls"][0]["extra"]["defer_counters"] is True, "precondition: batch 1 deferred"
    assert rec["finishes"] == [], "the whole-corpus sweep ran beside an import"
    assert out["counter_reconcile"]["closed"] is False
    assert "an import has claimed the machine" in out["counter_reconcile"]["deferred"]


def test_the_closing_sweep_holds_a_lease_and_stops_for_an_import(drain):
    """When it does run, the swap must wait for it rather than land under it (the lease),
    and it must stop at its next slice if an import claims the machine meanwhile."""
    state, rec = drain

    bv2._reindex_resume_worker(_Ctx())

    assert rec["finishes"] == [True]
    assert rec["leases"] == ["reindex-resume"] * 3, "one per batch, and one for the sweep"
    should_stop = rec["finish_kw"][0]["should_stop"]
    assert should_stop() is False
    state["exclusive"] = True
    assert should_stop() is True, "the sweep's stop is wired to the import window"


def test_a_clean_run_closes_a_marker_an_earlier_yield_left_open(drain):
    """The drain the queue restarts after an import may find the collector running and never
    defer, so it has no marker of its own -- the yielded run's must still be closed, or the
    counters read `estimated` for good."""
    state, rec = drain
    state["scheduler_running"] = True  # this run never gets the machine
    state["marker_open"] = True        # the yielded run's

    out = bv2._reindex_resume_worker(_Ctx())

    assert rec["deferrals"] == [], "precondition: this run opened nothing"
    assert rec["finishes"] == [True]
    assert out["counter_reconcile"]["left_by_an_earlier_run"] is True


def test_an_earlier_marker_is_left_alone_by_a_run_that_did_not_end_cleanly(drain):
    """Only a clean end takes on another run's sweep: a cancelled run leaves it, as does a
    run that is itself yielding to an import."""
    state, rec = drain
    state["scheduler_running"] = True
    state["marker_open"] = True

    out = bv2._reindex_resume_worker(_Ctx(stopping=True))

    assert rec["finishes"] == []
    assert "counter_reconcile" not in out


def test_the_persisted_rollup_is_still_off_so_a_lost_end_bump_is_still_bounded():
    """TRIPWIRE for the comment above the end bump in ``_reindex_resume_worker`` ("THE REMAINING
    BOUND"). A lost bump (a hard kill, or a failed ``_bump``) is bounded by the serving layers' one
    hour backstop only while the rollup is served from memory. The persisted store merges just the
    tail while the epoch is unchanged, so with it ON a lost bump is unbounded. It is off while the
    httpfs sha256 pins are blank. If this fails, the pins were filled: read that comment and add
    the persisted "bump owed" marker it names before the persisted serve goes live."""
    from pathlib import Path

    import yaml

    path = Path(__file__).resolve().parents[1] / "configs" / "external_artifacts.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    entries = data.get("artifacts", data) if isinstance(data, dict) else data
    entry = next(e for e in entries if isinstance(e, dict) and e.get("id") == "duckdb-httpfs-extension")
    pins = entry["binaries"]
    filled = {k: v["sha256"] for k, v in pins.items() if v.get("sha256")}
    assert not filled, (
        "the httpfs pins are filled for " + ", ".join(sorted(filled))
        + ": the persisted rollup can go live, and a lost end bump is then unbounded. "
        "WHAT TO DO: before the persisted serve goes live, add the persisted \"bump owed\" marker that "
        "'THE REMAINING BOUND' (in _reindex_resume_worker, src/api/backup_v2.py) names, then retire "
        "this test by deleting it with that comment's second half. FILLING THE PINS ALSO WAKES "
        "columnar.py's persisted open (src/analytics/columnar.py, the \"persisted open failed; in-memory\" "
        "warning): a failed open is logged there with exc_info=True, and its "
        "ATTACH statement carries the derived key, so route that log through the scrubber first."
    )


# --------------------------------------------------------------------------- #
# 5. The writer that arrives (write-gate holds, 2026-10-13)                   #
# --------------------------------------------------------------------------- #
#
# The drain's width is the CEILING on a batch; the policy it hands every batch lets the batch end early, at the hold
# target or when a writer is queued. The policy is the same on the exclusive path and the shared one: an operator who
# sets OO_REINDEX_COMMIT_BATCH=200 with the collector running has the most writers waiting of all.


def test_every_batch_gets_the_early_commit_policy_shared_or_exclusive(drain, monkeypatch):
    state, rec = drain
    monkeypatch.delenv("OO_REINDEX_HOLD_TARGET_S", raising=False)
    monkeypatch.setattr("src.database.writer.write_gate_waiters", lambda: 0)  # the real gate is the process's: a leaked waiter is not this test's
    _goes_online_after_the_first_read(monkeypatch)

    bv2._reindex_resume_worker(_Ctx())

    assert [c["commit_batch"] for c in rec["calls"]] == [500, 200], "one exclusive batch (row 446's width), one shared (R724)"
    policies = [c["extra"]["should_flush"] for c in rec["calls"]]
    assert all(callable(p) for p in policies), "both batches are handed the policy, the width alone is not enough"
    # The collector is running by now, so the batch that started idle is back on the general ten seconds (row 446).
    assert policies[0](3, 10.0) is True and policies[0](3, 9.0) is False, "the default target, ten seconds"


def test_a_target_of_zero_hands_the_drain_no_policy(drain, monkeypatch):
    state, rec = drain
    monkeypatch.setenv("OO_REINDEX_HOLD_TARGET_S", "0")

    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)

    assert [c["extra"]["should_flush"] for c in rec["calls"]] == [None, None], "0 is today's count-only rule"
    assert ctx.metrics["hold_target_seen"] == [0.0], "and the rule that ran is published beside the seconds"


def test_the_target_is_re_read_per_batch_and_published(drain, monkeypatch):
    """The operator may change the knob while a drain that runs for days is between two batches."""
    state, rec = drain
    monkeypatch.setattr("src.database.writer.write_gate_waiters", lambda: 0)
    targets = iter([25.0, 4.0])
    monkeypatch.setattr("src.backup.merge.reindex_hold_target_s", lambda: next(targets))
    # An operator who sets the general target sets the owned one too (row 446): no wider target rides on it.
    monkeypatch.setattr("src.backup.merge.reindex_owned_hold_target_s", lambda: 0.0)

    ctx = _Ctx()
    bv2._reindex_resume_worker(ctx)

    first, second = (c["extra"]["should_flush"] for c in rec["calls"])
    assert first(1, 24.9) is False and first(1, 25.0) is True
    assert second(1, 3.9) is False and second(1, 4.0) is True
    assert ctx.metrics["hold_target_seen"] == [4.0, 25.0]


def test_how_the_batches_ended_is_published_and_the_longest_is_a_max_not_a_sum(drain):
    state, rec = drain
    state["stats"] = {**state["stats"], "batch_commits": 3, "early_batch_commits": 2, "longest_batch_s": 8.5}
    ctx = _Ctx()

    bv2._reindex_resume_worker(ctx)

    assert ctx.metrics["batch_commits"] == 6 and ctx.metrics["early_batch_commits"] == 4
    assert ctx.metrics["longest_batch_s"] == 8.5, "two batches of 8.5 s are 8.5 s of worst hold, not 17"


def test_accumulate_keeps_the_worst_hold_and_skips_a_batch_that_measured_none():
    run: dict = {}
    bv2._accumulate(run, {"articles": 2, "longest_batch_s": 3.0, "batch_commits": 1}, commit_batch=200, idle=True)
    bv2._accumulate(run, {"articles": 2, "longest_batch_s": 11.0, "batch_commits": 2}, commit_batch=200, idle=True)
    # The width-1 path times no batch: ``reindex_articles`` says so with None (never 0.0, which would read as an instant hold).
    bv2._accumulate(run, {"articles": 2, "batch_commits": 0, "longest_batch_s": None}, commit_batch=1, idle=False)
    out = bv2._drain_metrics(run)
    assert out["longest_batch_s"] == 11.0
    assert out["batch_commits"] == 3
    assert "hold_target_seen" not in out, "a caller that passed no target publishes none"


def test_a_drain_of_width_one_batches_publishes_no_longest_hold_rather_than_an_instant_one():
    """A max against 0.0 would hide the skip in the test above: this run has nothing to be the maximum OF."""
    run: dict = {}
    for _ in range(2):
        bv2._accumulate(run, {"articles": 3, "batch_commits": 0, "longest_batch_s": None}, commit_batch=1, idle=False)
    out = bv2._drain_metrics(run)
    assert "longest_batch_s" not in out, "the collector was running: every article held the gate and no batch was timed"
    assert out["batch_commits"] == 0


# --------------------------------------------------------------------------- #
# 5. Standing aside while the storage guard is engaged (R398, B1)             #
# --------------------------------------------------------------------------- #
# The field's 80 and 220 GB write-ahead logs: a reader pinned the log, the guard paused collection, the housekeeping lane and the heavy
# reads, and THIS drain went on committing window after window because it never asked. It now waits where it holds nothing: before
# each batch, outside the call. A call that is running is asked to return at a window boundary from its second poll on (the first
# comes before the call has committed anything), the batch stays unstamped with its cursor, and the same batch is run again after
# the wait. A real guard, readings the test owns; the fake re-index polls ``should_stop`` once per "window" and RESUMES from the
# cursor the way the real one does (a call that was stopped has committed the windows before the stop).


def _windowed_reindex(monkeypatch, *, windows: int = 3, at_start=None, at_window=None, owed_relative: bool = False) -> list:
    """Replace the re-index with one that walks ``windows`` windows, polling ``should_stop`` before each as the real one does, and
    records what happened in order. ``at_start`` / ``at_window(w)`` are the test's hooks for engaging the guard mid-call. A batch that
    a call left unfinished continues from its cursor at the next call, and ``reindexed`` counts the windows of THIS call."""
    events: list = []
    cursor: dict[int, int] = {}

    def _reindex(batch_id, *, should_stop=None, stats=None, progress_cb=None, **_extra):
        events.append(("call", batch_id))
        first = cursor.get(batch_id, 0)
        if at_start is not None:
            at_start()
        for w in range(first, windows):
            if should_stop is not None and should_stop():
                events.append(("stopped", batch_id, w))
                return {"reindexed": w - first, "failed": 0}
            events.append(("window", batch_id, w))
            cursor[batch_id] = w + 1
            if progress_cb is not None:
                if owed_relative:  # the real one, newest first (row 423): its position over what was still owed when the call began
                    progress_cb(w + 1 - first, windows - first)
                else:
                    progress_cb(w + 1, windows)
            if at_window is not None:
                at_window(w)
        return {"reindexed": windows - first, "failed": 0}

    monkeypatch.setattr("src.backup.merge.reindex_imported_articles", _reindex)
    return events


def _start(ctx) -> tuple[threading.Thread, list]:
    out: list = []
    t = threading.Thread(target=lambda: out.append(bv2._reindex_resume_worker(ctx)), daemon=True)
    t.start()
    return t, out


def _says(ctx, frame: str) -> bool:
    return any(getattr(c.get("detail"), "i18n", None) == frame for c in list(ctx.progress))


def test_the_drain_waits_before_a_batch_while_the_log_is_pinned_and_then_goes_on_by_itself(drain, monkeypatch):
    g, readings = engaged_guard(monkeypatch, "wal")
    install(monkeypatch, g)
    events = _windowed_reindex(monkeypatch)
    ctx = _Ctx()

    t, out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG)), "the row says why it stands still"
    assert events == [], "no batch started while the latch held"
    healthy(readings)
    t.join(HANG_GUARD_S)
    assert not t.is_alive(), "the pause ended by itself when its cause did"
    assert [e for e in events if e[0] == "call"] == [("call", 7), ("call", 9)]
    assert out[0]["articles_reindexed"] == 6 and out[0]["stopped"] is False
    lines = [getattr(c.get("detail"), "i18n", None) for c in ctx.progress if c.get("detail") is not None]
    last_pause = max(i for i, frame in enumerate(lines) if frame == sg.FRAME_STAND_ASIDE_LOG)
    assert lines[last_pause + 1] == "starting…", "after the pause the row reads what it read before it, not the pause"
    assert lines[last_pause + 2] == "import {batch} ({articles})"


def test_the_drive_latch_is_followed_too_and_says_so(drain, monkeypatch):
    g, readings = engaged_guard(monkeypatch, "disk")
    install(monkeypatch, g)
    events = _windowed_reindex(monkeypatch)
    ctx = _Ctx()

    t, _out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_DISK))
    assert events == []
    healthy(readings)
    t.join(HANG_GUARD_S)
    assert not t.is_alive() and len([e for e in events if e[0] == "call"]) == 2


def test_a_running_call_is_asked_to_return_between_windows_and_the_batch_goes_on_from_its_cursor(drain, monkeypatch):
    """The first poll comes before the call has committed anything (its session holds a checkout): the guard is not asked THERE. The
    latch is engaged as the call starts, so window 0 runs engaged, the call is asked to return at window 1, and the batch is run
    again from its cursor once the pause is over: no window twice, none skipped, and nothing waits inside the call."""
    g, readings = healthy_guard(monkeypatch)
    install(monkeypatch, g)
    engaged_at_window: list[bool] = []
    events = _windowed_reindex(
        monkeypatch,
        at_start=lambda: engage(g, readings) if not engaged_at_window and g.kind() is None else None,
        at_window=lambda w: engaged_at_window.append(g.engaged) if w == 0 else None,
    )
    ctx = _Ctx()

    t, out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG)), "it stood aside once a window had committed"
    assert ("window", 7, 0) in events and engaged_at_window[:1] == [True], "the first poll did not stand aside, though the latch held"
    assert ("stopped", 7, 1) in events and ("window", 7, 1) not in events, "the call was asked to return at the second poll"
    assert [e for e in events if e[0] == "call"] == [("call", 7)], "and no call runs while the latch holds"
    healthy(readings)
    t.join(HANG_GUARD_S)
    assert not t.is_alive()
    assert [e for e in events if e[0] == "call"] == [("call", 7), ("call", 7), ("call", 9)], "the same batch again, then the next"
    assert [e[2] for e in events if e[0] == "window" and e[1] == 7] == [0, 1, 2], "every window of the batch ran once, in order"
    assert out[0]["stopped"] is False and out[0]["articles_reindexed"] == 6
    done = [c["done"] for c in ctx.progress if "done" in c]
    assert done == [0, 1, 2, 3, 5, 6, 7], "the bar counts a batch's articles once, though its batch took two passes (4 + 1 at the next batch's first window)"
    ended = [b for b in out[0]["batches"] if b.get("ended_for_storage_guard")]
    assert [(b["batch_id"], b["reindexed"]) for b in ended] == [(7, 1)], "the pass the guard ended is published as such"


def test_the_bar_never_moves_back_when_the_guard_ends_a_pass_and_the_call_counts_from_what_is_owed(drain, monkeypatch):
    """Row 534 (measured on a 1.1M store: "2,000 of 10,000" fell back to "500 of 10,000" after each storage-guard pass): the real call
    reports its position over the articles still owed when it began, so the second pass of a batch counts from 1 again. The drain adds
    back what the batch's earlier passes finished, and the bar the task manager and the keyword views' note show only moves forward."""
    g, readings = healthy_guard(monkeypatch)
    install(monkeypatch, g)
    engaged_at_window: list[bool] = []
    events = _windowed_reindex(
        monkeypatch,
        at_start=lambda: engage(g, readings) if not engaged_at_window and g.kind() is None else None,
        at_window=lambda w: engaged_at_window.append(g.engaged) if w == 0 else None,
        owed_relative=True,
    )
    ctx = _Ctx()

    t, out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG))
    healthy(readings)
    t.join(HANG_GUARD_S)
    assert not t.is_alive()
    assert [e for e in events if e[0] == "call"] == [("call", 7), ("call", 7), ("call", 9)]
    done = [c["done"] for c in ctx.progress if "done" in c]
    # The same bar as the batch-position test above: the second pass of batch 7 goes on from 1, never back to it (before: 0, 1, 1, 2).
    assert done == [0, 1, 2, 3, 5, 6, 7], f"the bar moved back or counted an article twice: {done}"
    assert out[0]["articles_reindexed"] == 6


def test_the_bar_never_moves_back_when_articles_the_guard_ended_pass_counted_had_failed(drain, monkeypatch):
    """Row 534 (review): a failed article is counted by the pass that tried it but never stamped, so the next pass owes it again and
    reports a larger total than the stamps alone would give. Pass 1 of batch 7 counts 3 of 4 (2 of them failed, 1 stamped); pass 2
    owes 3 and counts from 1: the sum alone reads 2 after 3. The bar keeps its high-water mark and only moves forward."""
    g, readings = healthy_guard(monkeypatch)
    install(monkeypatch, g)
    calls: dict[int, int] = {}

    def _reindex(batch_id, *, should_stop=None, stats=None, progress_cb=None, **_extra):
        calls[batch_id] = calls.get(batch_id, 0) + 1
        first_pass = batch_id == 7 and calls[batch_id] == 1
        owed = 4 if first_pass else 3
        for i in range(owed):
            if should_stop is not None and should_stop():
                return {"reindexed": 1, "failed": 2}
            if progress_cb is not None:
                progress_cb(i + 1, owed)
            if first_pass and i == 2:
                engage(g, readings)  # the guard engages after the third article; the next poll ends the pass
        return {"reindexed": owed, "failed": 0}

    monkeypatch.setattr("src.backup.merge.reindex_imported_articles", _reindex)
    ctx = _Ctx()

    t, _out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG))
    healthy(readings)
    t.join(HANG_GUARD_S)
    assert not t.is_alive()
    assert calls == {7: 2, 9: 1}
    done = [c["done"] for c in ctx.progress if "done" in c]
    assert done == sorted(done), f"the bar moved back: {done}"
    assert done[:4] == [0, 1, 2, 3] and 2 not in done[4:], done


def test_the_drain_holds_no_corpus_lease_while_it_stands_aside(drain, monkeypatch, tmp_path):
    """The REAL lease, asked the way a restore's swap asks (``wait_for_quiescence``): a drain parked inside its lease would make the
    swap refuse after hours of work, for a holder that is doing nothing for as long as the latch lasts."""
    from src.database import corpus_lease as cl

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("src.database.corpus_lease.corpus_lease", _REAL_LEASE)
    g, readings = healthy_guard(monkeypatch)
    install(monkeypatch, g)
    engaged_once: list[bool] = []
    _windowed_reindex(monkeypatch, at_window=lambda w: (engaged_once.append(True), engage(g, readings)) if w == 0 and not engaged_once else None)
    ctx = _Ctx()

    t, _out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG))
    assert cl.wait_for_quiescence(0.3) == [], "nothing a swap would wait for is held by a drain that waits"
    healthy(readings)
    t.join(HANG_GUARD_S)
    assert not t.is_alive()


def test_a_stop_during_the_wait_ends_the_drain_as_a_stop(drain, monkeypatch):
    g, _readings = engaged_guard(monkeypatch, "wal")
    install(monkeypatch, g)
    events = _windowed_reindex(monkeypatch)
    ctx = _Ctx()

    t, out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG))
    ctx.stopping = True
    t.join(HANG_GUARD_S)
    assert not t.is_alive(), "a stop reaches a drain that is standing aside"
    assert out[0]["stopped"] is True and out[0]["paused_for_import"] is False
    assert events == []


def test_an_import_claiming_the_machine_ends_the_wait_and_the_drain_yields(drain, monkeypatch):
    state, _rec = drain
    g, _readings = engaged_guard(monkeypatch, "wal")
    install(monkeypatch, g)
    events = _windowed_reindex(monkeypatch)
    ctx = _Ctx()

    t, out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG))
    state["exclusive"] = True
    t.join(HANG_GUARD_S)
    assert not t.is_alive(), "the lease the import's swap waits for is not held by a drain that waits"
    assert out[0]["stopped"] is True and out[0]["paused_for_import"] is True
    assert events == []


def test_a_stop_during_a_wait_between_windows_leaves_the_batch_to_resume(drain, monkeypatch):
    g, readings = healthy_guard(monkeypatch)
    install(monkeypatch, g)
    events = _windowed_reindex(monkeypatch, at_window=lambda w: engage(g, readings) if w == 0 else None)
    ctx = _Ctx()

    t, out = _start(ctx)
    assert wait_until(lambda: _says(ctx, sg.FRAME_STAND_ASIDE_LOG))
    ctx.stopping = True
    t.join(HANG_GUARD_S)
    assert not t.is_alive()
    assert ("stopped", 7, 1) in events, "the re-index was told to stop at the window boundary, as for any stop"
    assert out[0]["stopped"] is True
    assert [e for e in events if e[0] == "call"] == [("call", 7)], "and the batch was not run again"


def test_a_guard_that_is_off_or_calm_costs_the_drain_nothing(drain, monkeypatch):
    g, _readings = healthy_guard(monkeypatch)
    install(monkeypatch, g)
    events = _windowed_reindex(monkeypatch)
    out = bv2._reindex_resume_worker(_Ctx())
    assert out["articles_reindexed"] == 6 and out["stopped"] is False
    assert len([e for e in events if e[0] == "window"]) == 6
    # engaged but switched off (OO_STORAGE_GUARD=0): the same
    engaged, _r = engaged_guard(monkeypatch, "wal")
    install(monkeypatch, engaged)
    monkeypatch.setenv("OO_STORAGE_GUARD", "0")
    events = _windowed_reindex(monkeypatch)
    assert bv2._reindex_resume_worker(_Ctx())["articles_reindexed"] == 6 and len(events) == 8


def test_a_guard_that_cannot_be_consulted_never_fails_the_drain(drain, monkeypatch):
    g, _readings = engaged_guard(monkeypatch, "wal")

    def _broken(*_a, **_k):
        raise RuntimeError("the guard is gone")

    monkeypatch.setenv("OO_STORAGE_GUARD", "1")
    monkeypatch.setattr(sg, "storage_guard", g)
    monkeypatch.setattr(g, "wait_if_engaged", _broken)
    monkeypatch.setattr(g, "engaged_now", _broken)  # the reading inside a running call, too
    events = _windowed_reindex(monkeypatch)
    out = bv2._reindex_resume_worker(_Ctx())
    assert out["articles_reindexed"] == 6 and out["stopped"] is False and len(events) == 8

