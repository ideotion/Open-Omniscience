"""
Tests for the BULK source-qualification background job (src/catalog/qualify_job.py).

In-memory SQLite + injected session_factory/fetcher/now_fn — no network, runs in CI.
Covers: draining a backlog across several batches, honest completion when the backlog
empties, cooperative cancel, the clean airplane pause, the memory-guard pause, the
no-progress breaker (candidates that can never be evaluated), and a wiring guard that
COMPOSES the real routes (router prefix + decorator) against the frontend caller — the
slice-1c 404 lesson.
"""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import sessionmaker

from src.catalog.qualification import STATUS_QUALIFIED, STATUS_UNQUALIFIED
from src.catalog.qualify_job import initial_backlog_estimate, run_bulk_qualification
from src.database.models import Article, Base, Source
from src.ingest import activate_kill_switch, clear_kill_switch
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import app_js

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def db():
    engine = app_sqlite_engine(
        ":memory:", future=True, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


@pytest.fixture()
def scope(db):
    """A session factory that yields the SAME test session (never closes it)."""

    @contextmanager
    def _scope():
        yield db
        db.commit()

    return _scope


class _Ctx:
    """A stand-in JobContext: cooperative stop + recorded progress."""

    def __init__(self, stop_after: int | None = None):
        self.progress: list[dict] = []
        self._stop_after = stop_after
        self._stopped = False

    @property
    def stopping(self) -> bool:
        return self._stopped

    def set_progress(self, **kw):
        self.progress.append(kw)
        if self._stop_after is not None and len(self.progress) > self._stop_after:
            self._stopped = True


def _add_unqualified(db, n: int, *, rss=True):
    for i in range(n):
        db.add(Source(
            name=f"s{i}", domain=f"bulk-{i}.example",
            rss_url=(f"https://bulk-{i}.example/rss" if rss else None),
            enabled=True, status=STATUS_UNQUALIFIED,
        ))
    db.commit()


def _always_no_evidence_pass(db, fetcher, per_pass, now, *,
                             cohort_provider=None, should_pause=None):
    """A fake qualification_pass that always reports zero evidence — models the
    permanently-unresolvable-candidates case without touching real source_audit
    machinery (kept a pure unit test of the DRIVER loop, not the judging)."""
    from src.catalog.qualification import select_due_disqualified, select_unqualified

    candidates = select_unqualified(db, limit=per_pass)
    remaining = per_pass - len(candidates)
    if remaining > 0:
        candidates += select_due_disqualified(db, now=now, limit=remaining)
    if not candidates:
        return {"enabled": True, "evaluated": 0}
    return {"enabled": True, "evaluated": len(candidates), "qualified": 0,
            "disqualified": 0, "no_evidence": len(candidates), "trial_fetch_errors": 0}


def test_the_real_pass_never_livelocks_on_permanently_stuck_candidates(db, scope, monkeypatch):
    """End-to-end proof through run_bulk_qualification itself (not a stub), using the
    REAL qualification.run_qualification_pass -- the adversarial-review finding,
    reproduced live before the fix: 30 feed-less, forever-zero-evidence sources ahead
    of one genuinely resolvable source in id order must not starve the resolvable one.
    trial_fetch is stubbed to a no-op (no network in a unit test); the "good" source
    carries a REAL pre-existing article so it has genuine evidence from the start."""
    import src.catalog.qualification as qmod

    monkeypatch.setattr(qmod, "trial_fetch", lambda session, source, fetcher, **kw: {})

    for i in range(30):
        db.add(Source(name=f"stuck{i}", domain=f"stuck{i}.example", rss_url=None,
                      enabled=True, status=STATUS_UNQUALIFIED))
    db.commit()
    good = Source(name="good", domain="good.example", rss_url="https://good.example/rss",
                  enabled=True, status=STATUS_UNQUALIFIED)
    db.add(good)
    db.commit()
    db.add(Article(
        url=f"https://good.example/{uuid.uuid4().hex}",
        canonical_url=f"https://good.example/{uuid.uuid4().hex}",
        source_id=good.id, title="Real article", content="x " * 200,
        language="en", hash=uuid.uuid4().hex + uuid.uuid4().hex, word_count=200,
    ))
    db.commit()

    ctx = _Ctx()
    out = run_bulk_qualification(
        ctx, batch_size=10, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    db.refresh(good)
    assert good.status == STATUS_QUALIFIED, (
        "a resolvable candidate must not be starved by permanently-stuck ones "
        f"(bulk job result: {out})"
    )
    stuck_statuses = {
        s.status for s in db.query(Source).filter(Source.domain.like("stuck%")).all()
    }
    assert stuck_statuses == {STATUS_UNQUALIFIED}  # never silently qualified either


def test_drains_the_backlog_across_several_batches(db, scope, monkeypatch):
    _add_unqualified(db, 25)

    # Stub the pass to instantly qualify everything (no real trial fetch/source_audit).
    def _pass(session, fetcher, batch_size, now, *,
              cohort_provider=None, should_pause=None):
        from src.catalog.qualification import select_unqualified

        cands = select_unqualified(session, limit=batch_size)
        for c in cands:
            c.status = STATUS_QUALIFIED
        session.commit()
        return {"enabled": True, "evaluated": len(cands), "qualified": len(cands),
                "disqualified": 0, "no_evidence": 0, "trial_fetch_errors": 0}

    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _pass)

    ctx = _Ctx()
    out = run_bulk_qualification(
        ctx, batch_size=10, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    assert out["complete"] is True
    assert out["evaluated"] == 25
    assert out["qualified"] == 25
    assert out["batches_run"] == 4  # 10 + 10 + 5, then a 4th call finds 0 -> complete
    remaining = db.query(Source).filter_by(status=STATUS_UNQUALIFIED).count()
    assert remaining == 0


def test_reports_initial_backlog_estimate(db):
    _add_unqualified(db, 7)
    est = initial_backlog_estimate(db)
    assert est == {"unqualified": 7, "due_disqualified": 0}


def test_cooperative_cancel_stops_and_reports_progress_is_saved(db, scope, monkeypatch):
    _add_unqualified(db, 20)

    def _pass(session, fetcher, batch_size, now, *,
              cohort_provider=None, should_pause=None):
        from src.catalog.qualification import select_unqualified

        cands = select_unqualified(session, limit=batch_size)
        for c in cands:
            c.status = STATUS_QUALIFIED
        session.commit()
        return {"enabled": True, "evaluated": len(cands), "qualified": len(cands),
                "disqualified": 0, "no_evidence": 0, "trial_fetch_errors": 0}

    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _pass)

    ctx = _Ctx(stop_after=1)  # stop after the first progress report
    out = run_bulk_qualification(
        ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    assert out["complete"] is False
    assert "cancelled" in out["paused_reason"]
    assert out["batches_run"] < 4  # did not finish draining 20 sources at batch_size=5
    remaining = db.query(Source).filter_by(status=STATUS_UNQUALIFIED).count()
    assert remaining > 0  # genuinely stopped partway, not silently finished


def test_pauses_cleanly_under_airplane_mode(db, scope, monkeypatch):
    _add_unqualified(db, 5)
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)
    activate_kill_switch()
    try:
        ctx = _Ctx()
        out = run_bulk_qualification(
            ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
        )
    finally:
        clear_kill_switch()
    assert out["complete"] is False
    assert "airplane" in out["paused_reason"]
    assert out["batches_run"] == 0  # never even attempted a batch


def test_pauses_when_the_fetch_mode_changed_and_names_it(db, scope, monkeypatch):
    """Row 1349: the run's fetcher sends nothing more after the change, so the run pauses instead of judging sources unread."""
    import src.safety.transport_watch as tw

    _add_unqualified(db, 5)
    monkeypatch.setenv("OO_FETCH_MODE", "transparent")
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)
    fetcher = SimpleNamespace(transport_watch=tw.TransportWatch())
    monkeypatch.setenv("OO_FETCH_MODE", "protected")
    monkeypatch.setenv("OO_HTTP_PROXY", "socks5h://127.0.0.1:9050")
    tw.bump()
    out = run_bulk_qualification(_Ctx(), batch_size=5, fetcher=fetcher, session_factory=scope, sleep_s=0.0)
    assert out["complete"] is False and out["batches_run"] == 0
    assert out["paused_reason"] == "the fetch mode changed or could not be read — progress is saved, start again to resume"


def test_pauses_under_the_memory_guard(db, scope, monkeypatch):
    _add_unqualified(db, 5)
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)
    from src.scheduler import memguard

    monkeypatch.setattr(memguard.memory_guard, "poll", lambda: True)
    monkeypatch.setattr(memguard.memory_guard, "state", lambda: {"reason": "test pressure"})
    ctx = _Ctx()
    out = run_bulk_qualification(
        ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    assert out["complete"] is False
    assert "test pressure" in out["paused_reason"]
    assert out["batches_run"] == 0


def test_stops_honestly_after_consecutive_no_progress_batches(db, scope, monkeypatch):
    # Enough sources that a naive loop would otherwise run forever re-selecting them
    # (each batch reports evaluated>0 but qualified+disqualified==0 every time).
    _add_unqualified(db, 50, rss=False)  # no rss_url -> zero evidence every batch
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)

    ctx = _Ctx()
    out = run_bulk_qualification(
        ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    assert out["complete"] is False
    assert "no evidence to judge" in out["paused_reason"]
    assert out["no_evidence"] > 0
    assert out["qualified"] == 0 and out["disqualified"] == 0
    # Every candidate stayed unqualified — nothing silently stamped.
    remaining = db.query(Source).filter_by(status=STATUS_UNQUALIFIED).count()
    assert remaining == 50


def test_a_no_progress_stop_is_VISIBLE_in_the_progress_line_not_only_in_the_result(
    db, scope, monkeypatch
):
    """The 0.4 release run's job ended "done", "starting…", 0 of 17,082.

    Every batch came back no-evidence, and the progress line was written only after a
    batch that judged something, so nothing the task manager reads ever moved. The
    reason the run stopped was in the job's result alone.
    """
    _add_unqualified(db, 50, rss=False)
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)

    ctx = _Ctx()
    out = run_bulk_qualification(
        ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    last = ctx.progress[-1]
    assert last["detail"] != "starting…"
    assert "no evidence to judge" in last["detail"]
    assert "no-evidence" in last["detail"]
    assert last["done"] == out["evaluated"] > 0
    # Each no-evidence batch reported as it happened, not only the last one.
    assert len(ctx.progress) >= out["batches_run"] + 1


def test_a_finished_run_says_it_finished(db, scope, monkeypatch):
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)
    ctx = _Ctx()
    run_bulk_qualification(ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0)
    assert ctx.progress[-1]["detail"].startswith("finished: nothing left to judge")


def test_a_paused_run_names_its_pause_in_the_progress_line(db, scope):
    _add_unqualified(db, 3)
    activate_kill_switch()
    try:
        ctx = _Ctx()
        run_bulk_qualification(
            ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
        )
    finally:
        clear_kill_switch()
    assert "airplane mode" in ctx.progress[-1]["detail"]


def test_resume_after_cancel_finishes_the_backlog_with_no_double_stamps(db, scope, monkeypatch):
    """No persisted cursor by design -- Source.status IS the durable progress marker.
    A cancelled run resumed by simply calling run_bulk_qualification again must finish
    the WHOLE backlog with each source stamped EXACTLY once (no double-counted
    SourceQualificationAttempt rows, no re-judging an already-qualified source)."""
    from src.database.models import SourceQualificationAttempt

    _add_unqualified(db, 12)

    calls = {"n": 0}

    def _pass(session, fetcher, batch_size, now, *,
              cohort_provider=None, should_pause=None):
        from src.catalog.qualification import select_unqualified

        calls["n"] += 1
        cands = select_unqualified(session, limit=batch_size)
        for c in cands:
            c.status = STATUS_QUALIFIED
            session.add(SourceQualificationAttempt(
                source_id=c.id, attempted_at=now, verdict=STATUS_QUALIFIED,
                criteria_version="test",
            ))
        session.commit()
        return {"enabled": True, "evaluated": len(cands), "qualified": len(cands),
                "disqualified": 0, "no_evidence": 0, "trial_fetch_errors": 0}

    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _pass)

    # First run: cancel after the very first progress report (partial drain).
    out1 = run_bulk_qualification(
        _Ctx(stop_after=1), batch_size=3, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    assert out1["complete"] is False
    partially_qualified = db.query(Source).filter_by(status=STATUS_QUALIFIED).count()
    assert 0 < partially_qualified < 12

    # "Resume" is just calling it again -- no cursor file, no special resume flag.
    out2 = run_bulk_qualification(
        _Ctx(), batch_size=3, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    assert out2["complete"] is True
    assert db.query(Source).filter_by(status=STATUS_UNQUALIFIED).count() == 0
    assert db.query(Source).filter_by(status=STATUS_QUALIFIED).count() == 12
    # Exactly one attempt row per source -- the resumed run never re-selected an
    # already-qualified source (select_unqualified excludes it by construction).
    assert db.query(SourceQualificationAttempt).count() == 12


def test_never_a_score_key_anywhere_in_the_payload(db, scope, monkeypatch):
    _add_unqualified(db, 3)
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)
    ctx = _Ctx()
    out = run_bulk_qualification(
        ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    banned = ("score", "ranking", "rating", "grade")

    def _walk(o, path=""):
        if isinstance(o, dict):
            for k, v in o.items():
                assert not any(b in k.lower() for b in banned), f"{path}.{k}"
                _walk(v, f"{path}.{k}")

    _walk(out)


def test_empty_backlog_is_a_clean_immediate_complete(db, scope, monkeypatch):
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)
    ctx = _Ctx()
    out = run_bulk_qualification(
        ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0
    )
    assert out == {
        "complete": True, "batches_run": 1, "evaluated": 0, "qualified": 0,
        "disqualified": 0, "no_evidence": 0, "trial_fetch_errors": 0,
        "not_enough_data": 0, "not_enough_data_undated": 0,  # R845
        "initial_backlog": {"unqualified": 0, "due_disqualified": 0},
    }


# --------------------------------------------------------------------------- #
# C5 (2026-07-24 throughput brief): the worker resolves a HARDWARE-AWARE default
# batch size when the caller omits one, but an explicit value always wins over
# the power profile — the admission logic itself (qualification_pass) is
# untouched by any of this (proven by every test above staying green unchanged).
# --------------------------------------------------------------------------- #


def test_worker_resolves_a_hardware_aware_default_when_batch_size_is_omitted(monkeypatch):
    from src.api.source_management import _bulk_qualification_worker

    captured: dict = {}

    def _fake_run_bulk_qualification(ctx, *, batch_size):
        captured["batch_size"] = batch_size
        return {"complete": True}

    monkeypatch.setattr(
        "src.catalog.qualify_job.run_bulk_qualification", _fake_run_bulk_qualification
    )
    monkeypatch.delenv("OO_QUALIFICATION_BATCH_SIZE", raising=False)
    monkeypatch.delenv("OO_POWER_PROFILE", raising=False)

    _bulk_qualification_worker(object(), batch_size=None)
    assert captured["batch_size"] == 20  # Optimized == the prior hard-coded default

    monkeypatch.setenv("OO_POWER_PROFILE", "max")
    _bulk_qualification_worker(object(), batch_size=None)
    assert captured["batch_size"] == 100  # a capable box digests far more per batch


def test_an_explicit_batch_size_always_wins_over_the_power_profile(monkeypatch):
    from src.api.source_management import _bulk_qualification_worker

    captured: dict = {}

    def _fake_run_bulk_qualification(ctx, *, batch_size):
        captured["batch_size"] = batch_size
        return {"complete": True}

    monkeypatch.setattr(
        "src.catalog.qualify_job.run_bulk_qualification", _fake_run_bulk_qualification
    )
    monkeypatch.setenv("OO_POWER_PROFILE", "max")  # would resolve to 100 if consulted
    _bulk_qualification_worker(object(), batch_size=7)
    assert captured["batch_size"] == 7


# --------------------------------------------------------------------------- #
# Wiring guard (the slice-1c 404 lesson): COMPOSE the backend routes from the
# router prefix + decorators and require the frontend to call exactly those.
# --------------------------------------------------------------------------- #

def test_bulk_qualification_wiring_composes_end_to_end():
    api_src = (_ROOT / "src" / "api" / "source_management.py").read_text("utf-8")
    js_src = app_js()
    html_src = (_ROOT / "src" / "static" / "index.html").read_text("utf-8")

    prefix = re.search(r'APIRouter\(prefix="([^"]+)"', api_src).group(1)
    # source_management.py decorators carry a trailing ``, response_model=dict)`` (unlike
    # diagnostics.py's bare form) -- match up to the closing quote only, not the paren.
    decorated = set(re.findall(r'@router\.(?:get|post)\("(/qualify-bulk[^"]*)"', api_src))
    backend_routes = {prefix + d for d in decorated}
    assert backend_routes == {
        "/api/sources/qualify-bulk",
        "/api/sources/qualify-bulk/status",
        "/api/sources/qualify-bulk/cancel",
    }

    frontend_routes = set(re.findall(r'"(/api/sources/qualify-bulk[^"?]*)"', js_src))
    assert frontend_routes, "the frontend must call the bulk-qualification endpoints"
    assert frontend_routes - backend_routes == set()  # every JS call hits a real route

    # the Settings -> Sources panel wires the button + status line, consent-gated
    assert 'data-on-click="qualifyBulkStart(this)"' in html_src
    assert 'id="qualify-bulk-status"' in html_src
    # the consent gate comes before the request that starts the job (the held status line made the body longer, row 367)
    start = js_src.split("async function qualifyBulkStart", 1)[1]
    post = start.index('api("/api/sources/qualify-bulk", {method: "POST"})')
    assert "ensureOnline(" in start[:post]

    # the worker is a cooperatively-cancellable, WRITER background job
    assert '"qualify-sources-bulk"' in api_src
    assert "cancellable=True" in api_src.split('"qualify-sources-bulk"', 1)[1][:400]


@pytest.fixture(autouse=True)
def _judged_without_the_r845_evidence_gate(monkeypatch):
    """These tests pin how a source is JUDGED, on fixtures of a few undated articles. R845's gate (no verdict
    below 5 articles or without one published in the last 180 days) is pinned on its own in
    tests/test_not_enough_data_r845.py, so it is lifted here rather than every fixture being re-dated."""
    from src.catalog import qualification as _q

    monkeypatch.setattr(_q, "evidence_shortfall", lambda session, source_ids, *, now: {})


def test_a_run_whose_batches_all_lack_data_says_so_not_no_feed(db, scope, monkeypatch):
    """R845: batches whose sources all came back not_enough_data stop with that sentence. The no-feed one
    would name a cause that did not happen."""
    _add_unqualified(db, 3)

    def _all_not_enough(db, fetcher, per_pass, now, **_kw):
        return {"enabled": True, "evaluated": 3, "qualified": 0, "disqualified": 0, "no_evidence": 0,
                "not_enough_data": 3, "not_enough_data_undated": 1}

    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _all_not_enough)
    out = run_bulk_qualification(_Ctx(), batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0)
    assert out["paused_reason"] == (
        "Stopped: every source in the last batch has not enough data yet "
        "(fewer than 5 articles, or none in the last 180 days)."
    )
    assert out["not_enough_data"] >= 3 and out["not_enough_data_undated"] >= 1
    assert out["complete"] is False


# --- row 494: the task manager's line counts "not enough data", as the Sources panel does ---------------------------------


def _mixed_pass(db, fetcher, per_pass, now, **_kw):
    """Each batch: two sources with no evidence and one with not enough data (R845), none judged."""
    return {"enabled": True, "evaluated": 3, "qualified": 0, "disqualified": 0, "no_evidence": 2,
            "not_enough_data": 1, "not_enough_data_undated": 0}


def test_the_progress_line_counts_not_enough_data_and_the_reason_names_both_causes(db, scope, monkeypatch):
    _add_unqualified(db, 3)
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _mixed_pass)
    ctx = _Ctx()
    out = run_bulk_qualification(ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0)
    first, last = ctx.progress[1]["detail"], ctx.progress[-1]["detail"]  # [0] is "starting…"
    assert first.endswith("· 1 not enough data yet so far")
    assert first.i18n == "so far: {qualified} · {disqualified} · {no_evidence} · {not_enough}"
    assert first.vars["not_enough"] == {"i18n": "{n} source with not enough data yet", "vars": {"n": 1}}
    n = out["not_enough_data"]
    assert n >= 3 and f"· {n} not enough data yet)" in last
    assert last.i18n == "{reason} ({qualified} · {disqualified} · {no_evidence} · {not_enough})"
    assert last.vars["not_enough"]["i18n"] == "{n} sources with not enough data yet"
    # the reason names both causes, never "no evidence" alone
    assert "or not enough data yet" in out["paused_reason"] and "no reachable feed" in out["paused_reason"]
    assert out["paused_reason_i18n"].startswith("stopped after {n} consecutive batches that judged no source")


def test_with_no_not_enough_data_the_lines_are_as_before(db, scope, monkeypatch):
    _add_unqualified(db, 3)
    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _always_no_evidence_pass)
    ctx = _Ctx()
    out = run_bulk_qualification(ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0)
    assert ctx.progress[1]["detail"].i18n == "so far: {qualified} · {disqualified} · {no_evidence}"
    assert "not_enough" not in ctx.progress[1]["detail"].vars
    assert ctx.progress[-1]["detail"].i18n == "{reason} ({qualified} · {disqualified} · {no_evidence})"
    assert out["paused_reason_i18n"].startswith("stopped after {n} consecutive batches with no evidence to judge")


def test_the_new_frames_are_keyed_in_every_language():
    import json

    keys = [
        "so far: {qualified} · {disqualified} · {no_evidence} · {not_enough}",
        "finished: nothing left to judge ({qualified} · {disqualified} · {no_evidence} · {not_enough})",
        "{reason} ({qualified} · {disqualified} · {no_evidence} · {not_enough})",
        "stopped after {n} consecutive batches that judged no source — the remaining candidates had no evidence to judge "
        "(no reachable feed / no prior articles) or not enough data yet (fewer than 5 articles, or none in the last 180 "
        "days); they stay unqualified and will be retried on a later run",
    ]
    for p in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert d.get(k), (p.name, k)
            for slot in ("{n}",) if k.startswith("stopped") else ("{qualified}", "{not_enough}"):
                assert slot in d[k], (p.name, k)


def test_a_finished_run_counts_not_enough_data_with_its_undated_part(db, scope, monkeypatch):
    """Row 494 (the final read's two open paths): a run that ENDS with nothing left to judge carries the not-enough-data
    phrase too, and the plural phrase with undated sources passes {m} beside {n}."""
    _add_unqualified(db, 3)
    calls = {"n": 0}

    def _one_batch_then_empty(db, fetcher, per_pass, now, **_kw):
        calls["n"] += 1
        if calls["n"] > 1:
            return {"enabled": True, "evaluated": 0, "qualified": 0, "disqualified": 0, "no_evidence": 0}
        return {"enabled": True, "evaluated": 3, "qualified": 1, "disqualified": 0, "no_evidence": 0,
                "not_enough_data": 2, "not_enough_data_undated": 1}

    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _one_batch_then_empty)
    ctx = _Ctx()
    out = run_bulk_qualification(ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0)
    assert out["complete"] is True
    last = ctx.progress[-1]["detail"]
    assert last.i18n == "finished: nothing left to judge ({qualified} · {disqualified} · {no_evidence} · {not_enough})"
    assert last.vars["not_enough"] == {
        "i18n": "{n} sources with not enough data yet ({m} of them have no dated articles)",
        "vars": {"n": 2, "m": 1},
    }
    assert "2 not enough data yet" in last


def test_a_finished_run_without_not_enough_data_keeps_the_old_frame(db, scope, monkeypatch):
    _add_unqualified(db, 3)
    calls = {"n": 0}

    def _one_batch_then_empty(db, fetcher, per_pass, now, **_kw):
        calls["n"] += 1
        if calls["n"] > 1:
            return {"enabled": True, "evaluated": 0, "qualified": 0, "disqualified": 0, "no_evidence": 0}
        return {"enabled": True, "evaluated": 3, "qualified": 2, "disqualified": 1, "no_evidence": 0}

    monkeypatch.setattr("src.catalog.qualify_job.qualification_pass", _one_batch_then_empty)
    ctx = _Ctx()
    run_bulk_qualification(ctx, batch_size=5, fetcher=object(), session_factory=scope, sleep_s=0.0)
    last = ctx.progress[-1]["detail"]
    assert last.i18n == "finished: nothing left to judge ({qualified} · {disqualified} · {no_evidence})"
    assert "not_enough" not in last.vars
