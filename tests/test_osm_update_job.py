"""The OSM daily-update job: the consent and kill-switch gates, one worker, real progress, how a run ends, and the task-manager row
(v0.6.0 B1, S06-01 S1, the job and consent layer).

Expected values are written out from the fixtures (the sequence numbers and the two change files), never computed by the job. No test
here opens a socket: the mirror is the apply tests' own stand-in, handed in through the job's ``source_for`` seam.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.osm import apply as A
from src.osm import ingest
from src.osm import update_job as U
from tests import _osm_lane_helpers
from tests.test_osm_apply import DAY1, Mirror, _extract, _osc
from tests.wallclock_helpers import HANG_GUARD_S, wait_until

osm_lane_dir = _osm_lane_helpers.osm_lane_dir

DAY2 = _osc('<create><node id="40" version="1" timestamp="2025-01-12T00:00:00Z" lat="0.12" lon="0.12"><tag k="amenity" v="bench"/></node></create>')


@pytest.fixture
def cut(osm_lane_dir):
    path = _extract(osm_lane_dir)
    assert ingest.ingest_country(path, "ZZ", reader="python").status == "complete"
    U._reset_for_tests()
    yield path
    U.wait_idle(HANG_GUARD_S)
    U._reset_for_tests()


def _record(alpha3, alpha2, **kw):
    """A job record as the module keeps one, for tests that show how the task manager reads each state."""
    base = {"alpha3": alpha3, "alpha2": alpha2, "state": "queued", "queued_at": "2025-01-01T00:00:00+00:00", "started_at": None,
            "finished_at": None, "applied": 0, "owed": None, "outcome": None, "error_class": None}
    return {**base, **kw}


def _mirror_for(mirror):
    seen = []

    def source_for(region):
        seen.append(region)
        return mirror

    source_for.seen = seen
    return source_for


def _off():
    return False


def _on():
    return True


def test_a_request_without_the_consent_is_refused_and_creates_no_job(cut):
    built = []
    with pytest.raises(U.UpdateRefused) as err:
        U.request_update("ZZ", consent=False, source_for=lambda r: built.append(r), kill_switch=_off)
    assert err.value.kind == "consent" and "online consent" in str(err.value)
    assert U.jobs() == [] and built == []


def test_the_kill_switch_is_a_named_refusal_not_a_job_that_starts_and_fails(cut):
    built = []
    with pytest.raises(U.UpdateRefused) as err:
        U.request_update("ZZ", consent=True, source_for=lambda r: built.append(r), kill_switch=_on)
    assert err.value.kind == "kill-switch" and str(err.value) == A.KILL_SWITCH_TEXT
    assert U.jobs() == [] and built == []


def test_a_code_that_is_not_a_country_is_a_value_error_before_any_gate(cut):
    with pytest.raises(ValueError):
        U.request_update("not a country", consent=True, kill_switch=_off)
    assert U.jobs() == []


def test_two_files_are_applied_by_the_worker_and_the_job_says_how_it_went(cut):
    mirror = Mirror(102, {101: DAY1, 102: DAY2})
    source_for = _mirror_for(mirror)
    queued = U.request_update("ZZ", consent=True, source_for=source_for, kill_switch=_off)
    assert queued["started"] is True and queued["alpha3"] == "ZZZ" and queued["alpha2"] == "ZZ" and "_args" not in queued
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert (job["state"], job["outcome"], job["applied"], job["owed"]) == ("done", "applied", 2, 2)
    assert (job["from_sequence"], job["to_sequence"], job["owed_remaining"]) == (100, 102, None)
    assert source_for.seen == ["europe"], "the region comes from the cut's own extract name, not from the caller"
    assert job["started_at"] and job["finished_at"] and job["queued_at"]


def test_a_country_with_no_cut_is_queued_and_ends_not_ready_by_name(cut):
    U._reset_for_tests()
    U.request_update("FR", consent=True, source_for=_mirror_for(Mirror(1, {})), kill_switch=_off)
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert job["state"] == "done" and job["outcome"] == "not-ready" and "finished cut" in job["sentence"]
    assert "reason" not in job


def test_a_second_request_for_a_country_already_running_starts_nothing_new(cut):
    gate = threading.Event()
    mirror = Mirror(101, {101: DAY1})
    mirror.after_each = lambda seq: gate.wait(3 * HANG_GUARD_S)
    try:
        U.request_update("ZZ", consent=True, source_for=_mirror_for(mirror), kill_switch=_off)
        assert wait_until(lambda: any(c[0] == "diff" for c in mirror.calls))
        again = U.request_update("ZZ", consent=True, source_for=_mirror_for(mirror), kill_switch=_off)
        assert again["started"] is False and again["state"] == "running" and "_args" not in again
        assert len(U.jobs()) == 1
    finally:
        gate.set()
    assert U.wait_idle(HANG_GUARD_S)


def test_one_worker_runs_one_country_at_a_time_in_the_order_asked(cut):
    started, release, order = [], threading.Event(), []

    def runner(alpha3, **kw):
        started.append(alpha3)
        order.append(("start", alpha3))
        if alpha3 == "ZZZ":
            release.wait(3 * HANG_GUARD_S)
        order.append(("end", alpha3))
        return SimpleNamespace(outcome="current", reason="x", from_sequence=1, to_sequence=1, owed_remaining=None)

    try:
        U.request_update("ZZ", consent=True, kill_switch=_off, run=runner)
        assert wait_until(lambda: started == ["ZZZ"])
        U.request_update("FR", consent=True, kill_switch=_off, run=runner)
        states = {j["alpha3"]: j["state"] for j in U.jobs()}
        assert states == {"ZZZ": "running", "FRA": "queued"} and [j["alpha3"] for j in U.jobs()] == ["ZZZ", "FRA"]
        assert started == ["ZZZ"], "the second country has not started while the first holds the worker"
    finally:
        release.set()
    assert U.wait_idle(HANG_GUARD_S)
    assert order == [("start", "ZZZ"), ("end", "ZZZ"), ("start", "FRA"), ("end", "FRA")]


def test_a_run_that_raises_ends_failed_with_the_class_and_none_of_its_words(cut):
    def runner(alpha3, **kw):
        raise RuntimeError("tag name=Secret Clinic Street 5")

    U.request_update("ZZ", consent=True, kill_switch=_off, run=runner)
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert job["outcome"] == "failed" and job["error_class"] == "RuntimeError" and "Secret" not in repr(job)


def test_the_worker_survives_a_failed_run_and_takes_the_next_job(cut):
    calls = []

    def runner(alpha3, **kw):
        calls.append(alpha3)
        if alpha3 == "ZZZ":
            raise ValueError("boom")
        return SimpleNamespace(outcome="current", reason=None, from_sequence=1, to_sequence=1, owed_remaining=None)

    U.request_update("ZZ", consent=True, kill_switch=_off, run=runner)
    U.request_update("FR", consent=True, kill_switch=_off, run=runner)
    assert U.wait_idle(HANG_GUARD_S)
    assert calls == ["ZZZ", "FRA"] and {j["alpha3"]: j["outcome"] for j in U.jobs()} == {"ZZZ": "failed", "FRA": "current"}


def test_a_worker_that_finished_does_not_strand_the_next_request(cut):
    U.request_update("ZZ", consent=True, source_for=_mirror_for(Mirror(100, {})), kill_switch=_off)
    assert U.wait_idle(HANG_GUARD_S)
    U.request_update("FR", consent=True, source_for=_mirror_for(Mirror(100, {})), kill_switch=_off)
    assert U.wait_idle(HANG_GUARD_S)
    assert {j["state"] for j in U.jobs()} == {"done"} and len(U.jobs()) == 2


def test_progress_is_reported_once_the_files_owed_are_known_and_after_each_file(cut, osm_lane_dir):
    seen = []
    A.update_country(
        "ZZ", Mirror(102, {101: DAY1, 102: DAY2}), workdir=osm_lane_dir / "w", kill_switch=_off, on_progress=lambda done, owed: seen.append((done, owed))
    )
    assert seen == [(0, 2), (1, 2), (2, 2)]


def test_a_progress_callback_that_raises_never_ends_the_update(cut, osm_lane_dir):
    def bad(done, owed):
        raise RuntimeError("display broke")

    report = A.update_country("ZZ", Mirror(102, {101: DAY1, 102: DAY2}), workdir=osm_lane_dir / "w", kill_switch=_off, on_progress=bad)
    assert report.outcome == "applied" and report.to_sequence == 102


def test_update_country_takes_exactly_one_source(cut, osm_lane_dir):
    with pytest.raises(TypeError):
        A.update_country("ZZ", workdir=osm_lane_dir / "w")
    with pytest.raises(TypeError):
        A.update_country("ZZ", Mirror(1, {}), source_for=lambda r: Mirror(1, {}), workdir=osm_lane_dir / "w")


# ---- the HTTP face and the task-manager row ---------------------------------------------------------------------------------------- #


@pytest.fixture
def client(cut, monkeypatch):
    from src.api.main import app

    monkeypatch.setattr(U, "_default_source_for", _mirror_for(Mirror(102, {101: DAY1, 102: DAY2})))
    with TestClient(app) as c:
        yield c


def test_the_route_refuses_without_the_consent_and_under_the_kill_switch(client, monkeypatch):
    r = client.post("/api/osm/countries/ZZ/update", json={})
    assert r.status_code == 400 and "online consent" in r.json()["detail"]
    import src.ingest as ingest_pkg

    monkeypatch.setattr(ingest_pkg, "kill_switch_active", _on)
    r = client.post("/api/osm/countries/ZZ/update", json={"consent": True})
    assert r.status_code == 409 and r.json()["detail"] == A.KILL_SWITCH_TEXT
    assert client.get("/api/osm/updates").json() == {"jobs": []}


def test_the_route_rejects_a_code_that_is_not_a_country(client):
    assert client.post("/api/osm/countries/not-a-country/update", json={"consent": True}).status_code == 400


def test_the_route_queues_the_job_and_the_task_manager_lists_it_with_how_it_ended(client, monkeypatch):
    import src.ingest as ingest_pkg

    monkeypatch.setattr(ingest_pkg, "kill_switch_active", _off)
    r = client.post("/api/osm/countries/ZZ/update", json={"consent": True})
    assert r.status_code == 200 and r.json()["started"] is True
    assert U.wait_idle(HANG_GUARD_S)
    row = next(j for j in client.get("/api/jobs").json()["jobs"] if j["kind"] == "osm-update")
    assert row["id"] == "osm-update:ZZZ" and row["state"] == "done" and row["actions"] == []
    assert row["progress"] == {"done": 2, "total": 2, "unit": "files"}
    assert row["detail"] == "Updated to the newest daily change file."
    assert row["label_i18n"] == "Updating {country} with the daily map files" and row["label_vars"] == {"country": row["label"].split(" ", 1)[1].rsplit(" with", 1)[0]}
    assert "rate" not in row and "eta_seconds" not in row, "no rate and no ETA: the size of a change file is read when it is fetched"
    assert client.get("/api/osm/updates").json()["jobs"][0]["outcome"] == "applied"


@pytest.mark.parametrize(
    ("outcome", "state"),
    [("applied", "done"), ("current", "done"), ("rebaselined", "done"), ("rebaseline_needed", "failed"), ("rebaseline_extract_unusable", "failed"),
     ("rebaseline_failed", "failed"), ("rebaseline_not_started", "failed"), ("rebaseline_unrecorded", "failed"), ("refused", "failed"), ("unavailable", "failed"), ("failed", "failed"),
     ("not-ready", "failed"), ("stopped", "done"), ("superseded", "failed"), ("mirror-unreadable", "failed")],
)
def test_every_outcome_has_a_state_and_a_fixed_sentence(client, outcome, state):
    from src.api import jobs as J

    U._JOBS["ZZZ"] = _record("ZZZ", "ZZ", state="done", finished_at="2025-01-02T00:00:00+00:00", outcome=outcome)
    (row,) = J._osm_update_jobs()
    assert row["state"] == state and row["detail"] == U.OUTCOME_SENTENCES[outcome]


def test_every_outcome_the_apply_module_can_give_has_a_sentence():

    assert set(A.OUTCOMES) <= set(U.OUTCOME_SENTENCES), sorted(set(A.OUTCOMES) - set(U.OUTCOME_SENTENCES))


def test_a_queued_and_a_running_job_show_their_state_without_a_detail_line(cut):
    from src.api import jobs as J

    U._JOBS["ZZZ"] = _record("ZZZ", "ZZ", state="running", applied=3, owed=9)
    U._JOBS["FRA"] = _record("FRA", "FR")
    U._QUEUE.append("FRA")
    rows = {r["id"]: r for r in J._osm_update_jobs()}
    assert rows["osm-update:ZZZ"]["state"] == "running" and rows["osm-update:ZZZ"]["progress"] == {"done": 3, "total": 9, "unit": "files"}
    assert rows["osm-update:FRA"]["state"] == "queued" and rows["osm-update:FRA"]["progress"] is None
    assert "detail" not in rows["osm-update:ZZZ"] and "detail" not in rows["osm-update:FRA"]


def test_a_second_post_for_a_running_country_is_answered_not_a_500(client, monkeypatch):
    import src.ingest as ingest_pkg

    monkeypatch.setattr(ingest_pkg, "kill_switch_active", _off)
    gate = threading.Event()
    mirror = Mirror(101, {101: DAY1})
    mirror.after_each = lambda seq: gate.wait(3 * HANG_GUARD_S)
    monkeypatch.setattr(U, "_default_source_for", _mirror_for(mirror))
    try:
        first = client.post("/api/osm/countries/ZZ/update", json={"consent": True})
        assert first.status_code == 200 and first.json()["started"] is True
        assert wait_until(lambda: any(c[0] == "diff" for c in mirror.calls))
        again = client.post("/api/osm/countries/ZZ/update", json={"consent": True})
        assert again.status_code == 200 and again.json()["started"] is False and again.json()["state"] == "running"
    finally:
        gate.set()
    assert U.wait_idle(HANG_GUARD_S)


def test_the_route_serves_no_free_text_of_the_run(client, monkeypatch):
    import src.ingest as ingest_pkg

    monkeypatch.setattr(ingest_pkg, "kill_switch_active", _off)
    monkeypatch.setattr(U, "_default_source_for", _mirror_for(Mirror(1, {})))  # behind the cut's position: the run gives a sentence of its own
    assert client.post("/api/osm/countries/ZZ/update", json={"consent": True}).status_code == 200
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = client.get("/api/osm/updates").json()["jobs"]
    assert "reason" not in job and job["outcome"] and job["sentence"] in U.OUTCOME_SENTENCES.values()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the thread dies of the SystemExit on purpose
def test_an_interrupt_in_the_worker_marks_the_job_ended_and_the_next_request_gets_a_new_worker(cut):
    def exits(alpha3, **kw):
        raise SystemExit(3)

    U.request_update("ZZ", consent=True, kill_switch=_off, run=exits)
    assert wait_until(lambda: U.jobs() and U.jobs()[0]["state"] == "done")
    (job,) = U.jobs()
    assert job["outcome"] == "failed" and job["error_class"] == "SystemExit"
    assert wait_until(lambda: U._WORKER is None), "a dead worker is not left registered"

    def fine(alpha3, **kw):
        return SimpleNamespace(outcome="current", from_sequence=1, to_sequence=1, owed_remaining=None)

    U.request_update("FR", consent=True, kill_switch=_off, run=fine)
    assert U.wait_idle(HANG_GUARD_S)
    assert {j["alpha3"]: j["state"] for j in U.jobs()} == {"ZZZ": "done", "FRA": "done"}


def test_a_dead_worker_still_registered_is_replaced(cut):
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    U._WORKER = dead

    def fine(alpha3, **kw):
        return SimpleNamespace(outcome="current", from_sequence=1, to_sequence=1, owed_remaining=None)

    U.request_update("ZZ", consent=True, kill_switch=_off, run=fine)
    assert wait_until(lambda: U.jobs() and U.jobs()[0]["state"] == "done")


def test_a_kill_switch_thrown_between_two_files_stops_before_the_next_request(cut, osm_lane_dir):
    mirror = Mirror(102, {101: DAY1, 102: DAY2})
    thrown = []
    mirror.after_each = lambda seq: thrown.append(seq)
    report = A.update_country("ZZ", mirror, workdir=osm_lane_dir / "w", kill_switch=lambda: bool(thrown))
    assert (report.outcome, report.to_sequence, report.owed_remaining) == ("refused", 101, 1)
    assert [c for c in mirror.calls if c[0] == "diff"] == [("diff", 101)], "no request after the switch"


def test_a_country_the_catalogue_cannot_name_is_called_a_country_never_by_its_code(cut, monkeypatch):
    from src.api import jobs as J

    monkeypatch.setattr("src.catalog.countries.country_display_name", lambda value: None)
    U._JOBS["ZZZ"] = _record("ZZZ", "ZZ", state="queued")
    (row,) = J._osm_update_jobs()
    assert row["label"] == "Updating a country with the daily map files" and "ZZ" not in row["label"]


def test_a_worker_that_could_not_start_is_started_by_the_repeat_request_row867(cut, monkeypatch):
    class _Refusing:
        """The ``threading`` module as the job module sees it, with a ``Thread`` that cannot start."""

        def __getattr__(self, name):
            return getattr(threading, name)

        def Thread(self, *args, **kwargs):  # noqa: N802 - stands for threading.Thread
            class _T:
                def start(self):
                    raise RuntimeError("can't start new thread")

            return _T()

    gate = threading.Event()

    def held(alpha3, **kw):
        gate.wait(3 * HANG_GUARD_S)
        return SimpleNamespace(outcome="current", from_sequence=1, to_sequence=1, owed_remaining=None)

    with monkeypatch.context() as m:
        m.setattr(U, "threading", _Refusing())
        with pytest.raises(RuntimeError, match="can't start new thread"):
            U.request_update("ZZ", consent=True, kill_switch=_off, run=held)
        assert U._WORKER is None, "a thread that never started was left registered"
        assert U.wait_idle(HANG_GUARD_S)
        assert [(j["alpha3"], j["state"]) for j in U.jobs()] == [("ZZZ", "queued")]
    try:
        again = U.request_update("ZZ", consent=True, kill_switch=_off, run=held)
        assert again["started"] is False, "the job was already queued: the repeat request queues nothing new"
        assert wait_until(lambda: U.jobs()[0]["state"] == "running"), "the repeat request did not start a worker"
        worker = U._WORKER
        U.request_update("FR", consent=True, kill_switch=_off, run=held)
        U.request_update("FR", consent=True, kill_switch=_off, run=held)  # queued behind a live worker: nothing new starts
        assert U._WORKER is worker and len(U.jobs()) == 2
    finally:
        gate.set()
    assert U.wait_idle(HANG_GUARD_S)
    assert {j["alpha3"]: j["state"] for j in U.jobs()} == {"ZZZ": "done", "FRA": "done"}


# --- row 783: the job re-baselines when the daily files no longer reach back -----------------------------------------------------------
# Every test below goes through ``request_update`` and the worker, never ``rebaseline()`` alone: the gate clause is that the APP re-baselines.
from datetime import timedelta  # noqa: E402 - kept with the tests that use it

from src.versioned import store  # noqa: E402
from src.versioned.feed import cursor_row, open_gaps  # noqa: E402
from tests.test_osm_apply import SEQ0, T0, _country, _snapshot, _stamp  # noqa: E402

LATER = T0 + timedelta(days=200)  # the fresh extract: far past the ~90 days the mirror keeps
FAR = SEQ0 + 200


def _past_retention():
    """A mirror whose newest file is 100 days past the cut: the plan asks for a re-baseline before a single file is requested."""
    return Mirror(FAR, {}, state_time=lambda s: T0 + timedelta(days=100))


def _fresh(osm_lane_dir, *, seq=FAR, when=LATER, sub="downloads"):
    """The region's extract as the person downloaded it again: the same file name as the cut's, under another folder."""
    (osm_lane_dir / sub).mkdir(exist_ok=True)
    return _extract(osm_lane_dir / sub, seq=seq, when=when)


def _extract_for(path):
    asked = []

    def extract_for(region):
        asked.append(region)
        return path

    extract_for.asked = asked
    return extract_for


def _gaps():
    with store.lane_session("osm") as s:
        return [(g.reason, g.from_token, g.to_token) for g in open_gaps(s, A.feed_name("ZZZ"))]


def test_past_the_retention_the_job_re_baselines_from_the_finished_download_and_says_so(cut, osm_lane_dir, client):
    from src.api import jobs as J

    fresh = _fresh(osm_lane_dir)
    mirror = _past_retention()
    extract_for = _extract_for(fresh)
    U.request_update("ZZ", consent=True, source_for=_mirror_for(mirror), kill_switch=_off, extract_for=extract_for, reader="python")
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert (job["state"], job["outcome"], job["from_sequence"], job["to_sequence"]) == ("done", "rebaselined", SEQ0, FAR)
    assert job["owed_remaining"] is None and job["phase"] is None and job["error_class"] is None
    assert job["sentence"] == U.OUTCOME_SENTENCES["rebaselined"] and "cut again from the extract downloaded since" in job["sentence"]
    assert extract_for.asked == ["europe"], "the extract is looked up under the cut's own region"
    assert [c for c in mirror.calls if c[0] == "diff"] == [], "no change file was requested"
    # the country stands on the fresh cut, and the stretch between is a RETENTION gap (a re-baseline), never a hand re-cut
    row = _country()
    assert (row.status, row.extract_sequence, row.diff_sequence, row.extract_vintage) == ("complete", FAR, None, LATER)
    assert _gaps() == [("retention", str(SEQ0), str(FAR))]
    with store.lane_session("osm") as s:
        assert cursor_row(s, A.feed_name("ZZZ")).token == str(FAR)
    # the task manager reads it as a run that ended well, with the same sentence
    (tm,) = J._osm_update_jobs()
    assert tm["state"] == "done" and tm["detail"] == U.OUTCOME_SENTENCES["rebaselined"]
    assert client.get("/api/osm/updates").json()["jobs"][0]["outcome"] == "rebaselined"


def test_a_file_the_mirror_no_longer_holds_mid_run_re_baselines_after_the_files_before_it(cut, osm_lane_dir):
    from src.osm.trends import trends

    fresh = _fresh(osm_lane_dir)
    mirror = Mirror(103, {101: DAY1, 102: DAY2})  # 103 is gone from the mirror
    U.request_update("ZZ", consent=True, source_for=_mirror_for(mirror), kill_switch=_off, extract_for=_extract_for(fresh), reader="python")
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert (job["outcome"], job["from_sequence"], job["to_sequence"]) == ("rebaselined", 102, FAR), "the gap starts at the last file applied"
    assert _gaps() == [("retention", "102", str(FAR))]
    # what the map's trends lead reads: the stretch is a re-baseline («the mirror no longer held the change files, so the country was cut
    # again»), not «cut again by hand»
    tracked = trends("ZZZ")["tracked"]
    assert [g["kind"] for g in tracked["unobserved"]] == ["rebaseline"]
    assert tracked["unobserved"][0]["from_time"] == _stamp(102).isoformat() and tracked["unobserved"][0]["to_time"] == LATER.isoformat()


def test_the_next_update_after_the_re_baseline_continues_from_it_and_publishes_no_second_gap(cut, osm_lane_dir):
    fresh = _fresh(osm_lane_dir)
    U.request_update("ZZ", consent=True, source_for=_mirror_for(_past_retention()), kill_switch=_off, extract_for=_extract_for(fresh), reader="python")
    assert U.wait_idle(HANG_GUARD_S)
    nxt = Mirror(FAR + 1, {FAR + 1: _osc("")}, state_time=lambda s: LATER + timedelta(days=s - FAR))
    U.request_update("ZZ", consent=True, source_for=_mirror_for(nxt), kill_switch=_off, extract_for=_extract_for(None))
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert (job["outcome"], job["from_sequence"], job["to_sequence"]) == ("applied", FAR, FAR + 1)
    assert _gaps() == [("retention", str(SEQ0), str(FAR))], "no budget gap: the cursor already stood at the new baseline"


def test_with_no_finished_download_the_job_cuts_nothing_and_asks_for_the_extract(cut, osm_lane_dir):
    snap = _snapshot()
    extract_for = _extract_for(None)
    U.request_update("ZZ", consent=True, source_for=_mirror_for(_past_retention()), kill_switch=_off, extract_for=extract_for, reader="python")
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert job["outcome"] == "rebaseline_needed" and job["sentence"] == U.OUTCOME_SENTENCES["rebaseline_needed"]
    assert "Download its extract again, then update" in job["sentence"]
    assert extract_for.asked == ["europe"]
    assert _snapshot() == snap and _country().extract_sequence == SEQ0 and _gaps() == []


@pytest.mark.parametrize("seq", [SEQ0, None], ids=["not-newer", "no-position"])
def test_a_downloaded_extract_that_cannot_be_a_baseline_cuts_nothing_and_says_so(cut, osm_lane_dir, seq):
    snap = _snapshot()
    old = _fresh(osm_lane_dir, seq=seq, when=T0)
    U.request_update("ZZ", consent=True, source_for=_mirror_for(_past_retention()), kill_switch=_off, extract_for=_extract_for(old), reader="python")
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert job["outcome"] == "rebaseline_extract_unusable" and job["sentence"] == U.OUTCOME_SENTENCES["rebaseline_extract_unusable"]
    assert _snapshot() == snap and _country().status == "complete" and _gaps() == []


def _fail_rebaseline(osm_lane_dir):
    fresh = _fresh(osm_lane_dir)
    U.request_update("ZZ", consent=True, source_for=_mirror_for(_past_retention()), kill_switch=_off, extract_for=_extract_for(fresh), reader="python")
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert job["phase"] is None and "/secret/path" not in repr(job)
    return job


def test_a_re_cut_that_cannot_start_changes_nothing_and_says_so(cut, osm_lane_dir, monkeypatch):
    from src.osm import ingest as ingest_mod

    def refuses(*a, **kw):  # as a locked store or an unreadable file would, before the cut touches the row
        raise OSError("cannot open /secret/path")

    snap = _snapshot()
    monkeypatch.setattr(ingest_mod, "ingest_country", refuses)
    job = _fail_rebaseline(osm_lane_dir)
    assert (job["outcome"], job["error_class"]) == ("rebaseline_not_started", "OSError")
    assert job["sentence"] == U.OUTCOME_SENTENCES["rebaseline_not_started"] and "Nothing was changed" in job["sentence"]
    assert _snapshot() == snap and _country().status == "complete" and _gaps() == []


def test_a_re_cut_that_stops_among_the_objects_says_its_reading_did_not_finish(cut, osm_lane_dir, monkeypatch):
    """The country keeps its old date and stays readable, but some objects are the new file's: "nothing was changed" would be untrue."""
    from src.osm import block_read as B

    monkeypatch.setattr(B, "PIECE_BYTES", 1)
    fresh = _fresh(osm_lane_dir)
    fresh.write_bytes(_osm_lane_helpers.generator().build_in_blocks(replication=(int(LATER.timestamp()), FAR)))
    real, n = B._commit_piece, [0]

    def third_fails(*a, **kw):
        n[0] += 1
        if n[0] == 3:
            raise B.DiskFull(B.DISK_FULL)
        real(*a, **kw)

    monkeypatch.setattr(B, "_commit_piece", third_fails)
    U.request_update("ZZ", consent=True, source_for=_mirror_for(_past_retention()), kill_switch=_off, extract_for=_extract_for(fresh))
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert job["outcome"] == "read-unfinished" and job["sentence"] == U.OUTCOME_SENTENCES["read-unfinished"]
    assert _country().status == "complete" and _country().extract_sequence == SEQ0


def test_a_re_cut_that_breaks_inside_the_cut_says_the_map_data_cannot_be_used(cut, osm_lane_dir, monkeypatch):
    from src.osm import ingest as ingest_mod

    def breaks(*a, **kw):
        raise OSError("disk full at /secret/path")

    snap = _snapshot()
    with monkeypatch.context() as early:  # before the old objects went: the country stands as it did (row 1365)
        early.setattr(ingest_mod, "build_border", breaks)
        job = _fail_rebaseline(osm_lane_dir)
        assert (job["outcome"], job["error_class"]) == ("rebaseline_not_started", "OSError")
        assert _snapshot() == snap and _country().status == "complete"
    monkeypatch.setattr(ingest_mod.T, "classify", breaks)
    job = _fail_rebaseline(osm_lane_dir)
    assert (job["outcome"], job["error_class"]) == ("rebaseline_failed", "OSError")
    assert _country().status == "failed", "the sentence is true: every reader refuses a failed cut"
    assert _gaps() == [], "a cut that did not finish publishes no gap"


def test_a_finished_re_cut_whose_gap_could_not_be_written_says_so(cut, osm_lane_dir, monkeypatch):
    from src.versioned import feed as feedmod

    def unwritable(*a, **kw):
        raise OSError("disk full at /secret/path")

    real = feedmod.record_batch
    monkeypatch.setattr(feedmod, "record_batch", unwritable)
    job = _fail_rebaseline(osm_lane_dir)
    monkeypatch.setattr(feedmod, "record_batch", real)
    assert (job["outcome"], job["error_class"]) == ("rebaseline_unrecorded", "OSError")
    row = _country()
    assert (row.status, row.extract_sequence) == ("complete", FAR)
    assert _gaps() == [], "nothing was published: the sentence says the stretch could not be recorded"


def test_a_lookup_that_fails_keeps_the_runs_own_ending(cut, osm_lane_dir):
    def broken(region):
        raise OSError("downloads.json unreadable at /secret/path")

    snap = _snapshot()
    U.request_update("ZZ", consent=True, source_for=_mirror_for(_past_retention()), kill_switch=_off, extract_for=broken, reader="python")
    assert U.wait_idle(HANG_GUARD_S)
    (job,) = U.jobs()
    assert job["outcome"] == "rebaseline_needed" and job["error_class"] is None and _snapshot() == snap


def test_the_page_shows_the_re_cut_while_it_runs(cut, osm_lane_dir, monkeypatch):
    from src.osm import apply as apply_mod

    gate, seen = threading.Event(), threading.Event()
    real = apply_mod.rebaseline

    def slow(*a, **kw):
        seen.set()
        gate.wait(3 * HANG_GUARD_S)
        return real(*a, **kw)

    monkeypatch.setattr(apply_mod, "rebaseline", slow)
    fresh = _fresh(osm_lane_dir)
    try:
        U.request_update("ZZ", consent=True, source_for=_mirror_for(_past_retention()), kill_switch=_off, extract_for=_extract_for(fresh), reader="python")
        assert seen.wait(HANG_GUARD_S)
        (job,) = U.jobs()
        assert (job["state"], job["phase"]) == ("running", "rebaselining")
        from src.api import jobs as J

        (tm,) = J._osm_update_jobs()
        assert tm["state"] == "running" and tm["progress"] is None and tm["detail"] == U.REBASELINING_SENTENCE
    finally:
        gate.set()
    assert U.wait_idle(HANG_GUARD_S)
    assert U.jobs()[0]["outcome"] == "rebaselined"


def test_the_default_lookup_reads_only_a_finished_download_whose_file_is_there(osm_lane_dir, monkeypatch):
    import src.geo.osm_downloads as D

    f = osm_lane_dir / "europe-latest.osm.pbf"
    entries = []
    monkeypatch.setattr(D, "get_manager", lambda: SimpleNamespace(list=lambda: list(entries)))
    assert U._downloaded_extract("europe") is None
    entries[:] = [{"key": "europe", "status": "downloading", "dest": str(f)}, {"key": "asia", "status": "done", "dest": str(f)}]
    f.write_bytes(b"x")
    assert U._downloaded_extract("europe") is None, "a download still running writes into the same file"
    entries[:] = [{"key": "europe", "status": "done", "dest": str(f)}]
    assert U._downloaded_extract("europe") == f
    f.unlink()
    assert U._downloaded_extract("europe") is None, "a finished download whose file was removed is not a file"
