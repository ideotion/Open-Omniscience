"""The release run opens the network hours after the press: airplane mode turned on in between is the later word, and wins.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The person agrees to go online when they press Start. The run then makes a backup and test restores, and only after them goes
online for its soak. Before this fix that step cleared the kill switch whatever had happened since.
"""
from __future__ import annotations

import ast
import contextlib
from pathlib import Path

import pytest
from fastapi import HTTPException

import src.monitoring.release_run as rr
from src import ingest
from src.api import system
from tests.js_source_helper import function_source, python_function_source, read_static
from tests.test_release_run import FakeCtx, _params, fast  # noqa: F401 - the stubbed run

_REPO = Path(__file__).resolve().parents[1]
#: Every module that may open the network, by the call it makes. A new one is a new way to undo airplane mode: read it for a wait
#: between the person's press and the call, then add it here.
_OPENERS = {
    "src/ingest/__init__.py": {"note_operator_crossed_online", "clear_kill_switch", "clear_kill_switch_unless_engaged_since"},
    "src/api/system.py": {"note_operator_crossed_online", "set_network_mode", "clear_kill_switch", "clear_kill_switch_unless_engaged_since"},
    "src/api/scheduler.py": {"note_operator_crossed_online", "clear_kill_switch_unless_engaged_since"},
    "src/monitoring/release_run.py": {"go_online_unless_stopped_since"},
}


@pytest.fixture
def run(fast, monkeypatch):  # noqa: F811
    """The stubbed run with its REAL arming step; nothing starts a collector (OO_NO_SCHEDULER), and what would arm is recorded."""
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    monkeypatch.setattr(rr, "_arm_soak", _REAL_ARM)
    armed: list[dict] = []
    monkeypatch.setattr(system, "arm_unattended", lambda payload=None, epoch=None: armed.append(payload) or {"armed": True})
    # a Stop during the arming stops what it started; no real lane or collector here
    monkeypatch.setattr(system, "stand_down", lambda _reason: armed.append("stood down"))
    was = ingest.kill_switch_active()
    ingest.clear_kill_switch()
    try:
        yield fast, armed
    finally:
        ingest.activate_kill_switch() if was else ingest.clear_kill_switch()


_REAL_ARM, _REAL_COLLECT = rr._arm_soak, rr._collect


def _phases(res) -> dict:
    return {p["name"]: p for p in res["report"]["phases"]}


def _during_the_restore(monkeypatch, act):
    held = rr._fresh_install_restore

    def _restore(*a, **k):
        act()
        return held(*a, **k)

    monkeypatch.setattr(rr, "_fresh_install_restore", _restore)


def test_airplane_mode_turned_on_during_the_backup_or_the_restore_stays_on(run, monkeypatch):
    fast, armed = run  # noqa: F811
    _during_the_restore(monkeypatch, ingest.activate_kill_switch)
    res = rr.run_release_run(FakeCtx(), press_epoch=ingest.kill_switch_epoch(), **_params(fast["dest"]))
    assert ingest.kill_switch_active(), "the run turned airplane mode off again"
    got = _phases(res)
    assert not armed and "law" not in fast["calls"]
    assert got["arm_soak"]["status"] == "refused" and rr.STAYED_OFFLINE in got["arm_soak"]["detail"]
    for name in ("online_probes", "soak"):
        assert got[name]["status"] == "skipped" and got[name]["detail"] == rr.STAYED_OFFLINE
    assert res["report"]["outcome"] == "done", "the backup and the restore are still reported"
    assert rr.STAYED_OFFLINE in res["report"]["warnings"], "the page draws the warnings, not the phases"


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("comes_back", [False, True])
def test_airplane_mode_turned_on_during_the_arming_stops_what_it_started(run, monkeypatch, comes_back, fails):
    fast, armed = run  # noqa: F811

    def _arm(payload=None, epoch=None):
        ingest.activate_kill_switch()
        if comes_back:
            ingest.clear_kill_switch()
        if fails:
            raise RuntimeError("the library could not be read")
        return {"armed": False}

    monkeypatch.setattr(system, "arm_unattended", _arm)
    res = rr.run_release_run(FakeCtx(), press_epoch=ingest.kill_switch_epoch(), **_params(fast["dest"]))
    got = _phases(res)
    assert ingest.kill_switch_active() is not comes_back
    assert armed == ["stood down"]
    assert got["arm_soak"]["status"] == "refused" and got["soak"]["status"] == "skipped"


@pytest.mark.parametrize("comes_back", [None, "before", "during"])
def test_standing_down_leaves_the_network_as_the_person_put_it(monkeypatch, comes_back):
    from src.monitoring import expedition

    followed: list[bool] = []
    said: list[str] = []

    def _follow(online):
        followed.append(online)
        if comes_back == "during":
            ingest.clear_kill_switch()
        return {}

    monkeypatch.setattr(system, "_follow_network_mode", _follow)
    monkeypatch.setattr(expedition, "disarm", said.append)
    was = ingest.kill_switch_active()
    ingest.activate_kill_switch()
    try:
        if comes_back == "before":
            ingest.clear_kill_switch()
        system.stand_down("why")
        assert followed == {None: [False], "before": [], "during": [False, True]}[comes_back] and said == ["why"]
        assert ingest.kill_switch_active() is (comes_back is None)
    finally:
        ingest.activate_kill_switch() if was else ingest.clear_kill_switch()


def test_no_step_of_the_arming_starts_after_a_stop(monkeypatch):
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    from src.monitoring import expedition

    epoch, was = ingest.kill_switch_epoch(), ingest.kill_switch_active()
    monkeypatch.setattr(expedition, "arm", lambda **_k: pytest.fail("armed after the stop"))
    monkeypatch.setattr(expedition, "qualification_safety", lambda _db: ingest.activate_kill_switch() or {"safe": True, "reason": ""})
    monkeypatch.setattr("src.database.session.session_scope", lambda: contextlib.nullcontext(None))
    try:
        assert system.arm_unattended({}, epoch=epoch)["armed"] is False
        assert system.arm_unattended({}, epoch=epoch)["armed"] is False, "stopped before the first step"
    finally:
        if not was:
            ingest.clear_kill_switch()


def test_the_end_of_the_run_asks_nothing_of_the_network_either(run, monkeypatch):
    """The scoring probe belongs to the collect step, which a refused run still does."""
    fast, _armed = run  # noqa: F811
    read: dict = {}

    def _collect(ctx, run_):
        try:
            read.update(_REAL_COLLECT(ctx, run_))
        except rr._PhaseError as exc:  # the tiny library fails some readings; what was read is kept
            read.update(exc.partial)
        return read

    monkeypatch.setattr(rr, "_collect", _collect)
    monkeypatch.setattr(rr, "_ores_probe", lambda: pytest.fail("a refused run asked the network"))

    def _off_and_on():
        ingest.activate_kill_switch()
        ingest.clear_kill_switch()

    _during_the_restore(monkeypatch, _off_and_on)
    rr.run_release_run(FakeCtx(), press_epoch=ingest.kill_switch_epoch(), **_params(fast["dest"]))
    assert read["ores_probe"]["detail"] == rr.STAYED_OFFLINE


def test_a_resume_owes_the_probes_the_run_skipped_for_airplane_mode():
    def state(detail):
        phases = [{"name": "arm_soak", "status": "refused", "detail": detail},
                  {"name": "online_probes", "status": "skipped", "detail": detail}]
        return {"run_id": "r", "params": {}, "phases": phases, "warnings": [detail]}

    again = rr._Run.from_state(state(rr.STAYED_OFFLINE), "")
    assert not rr._phase(again, "online_probes") and rr.STAYED_OFFLINE not in again.warnings
    assert rr._phase(rr._Run.from_state(state("online probes were not requested"), ""), "online_probes")


def test_going_offline_and_back_in_between_is_left_as_the_person_put_it(run, monkeypatch):
    fast, armed = run  # noqa: F811

    def _off_and_on():
        ingest.activate_kill_switch()
        ingest.clear_kill_switch()

    _during_the_restore(monkeypatch, _off_and_on)
    res = rr.run_release_run(FakeCtx(), press_epoch=ingest.kill_switch_epoch(), **_params(fast["dest"]))
    assert not ingest.kill_switch_active()
    assert not armed and _phases(res)["arm_soak"]["status"] == "refused"


def test_a_run_nobody_stopped_arms_as_before(run):
    fast, armed = run  # noqa: F811
    res = rr.run_release_run(FakeCtx(), press_epoch=ingest.kill_switch_epoch(), **_params(fast["dest"]))
    got = _phases(res)
    assert got["arm_soak"]["status"] == got["soak"]["status"] == "measured" and len(armed) == 1
    assert not ingest.kill_switch_active() and "law" in fast["calls"]


def test_a_stop_between_the_press_and_the_job_s_thread_counts(run):
    fast, armed = run  # noqa: F811
    epoch = ingest.kill_switch_epoch()
    ingest.activate_kill_switch()
    res = rr.run_release_run(FakeCtx(), press_epoch=epoch, **_params(fast["dest"]))
    assert ingest.kill_switch_active() and not armed and _phases(res)["arm_soak"]["status"] == "refused"


def test_arming_never_touches_the_switch():
    """``arm_unattended`` runs after the one clear: a Stop pressed during it must hold."""
    names = {n.id for n in ast.walk(ast.parse(python_function_source(Path(system.__file__).read_text("utf-8"), "arm_unattended")))
             if isinstance(n, ast.Name)}
    assert not names & {"clear_kill_switch", "clear_kill_switch_unless_engaged_since", "set_network_mode"}


@pytest.mark.parametrize("route", ["release_run_start", "release_run_resume"])
def test_each_press_is_counted_before_its_job_starts(route, monkeypatch, tmp_path):
    from src.api.diagnostics import release_run as routes

    seen: list[dict] = []

    class _Job:
        def status(self):
            return {"state": "idle"}

        def start(self, **kw):
            seen.append(kw)
            return {}

    monkeypatch.setattr(routes, "_RELEASE_RUN_JOB", _Job())
    monkeypatch.setattr(rr, "resume_preflight", lambda *_a, **_k: {})
    monkeypatch.setattr("src.monitoring.p0_validation.validate_dest_dir", lambda *_a, **_k: tmp_path)

    def press():
        if route == "release_run_start":
            return routes.release_run_start(routes.ReleaseRunBody(dest_dir=str(tmp_path), passphrase="a long enough one"))
        return routes.release_run_resume(None)

    was = ingest.kill_switch_active()
    try:
        ingest.activate_kill_switch()  # after the popup's answer, before the request: the later word
        with pytest.raises(HTTPException) as refused:
            press()
        assert refused.value.status_code == 409 and refused.value.detail == routes._AIRPLANE_FIRST and not seen
        ingest.clear_kill_switch()
        press()
        assert seen[0]["press_epoch"] == ingest.kill_switch_epoch()
    finally:
        ingest.activate_kill_switch() if was else ingest.clear_kill_switch()


def test_no_other_module_opens_the_network():
    names = set().union(*_OPENERS.values()) | {"set_network_mode", "unattended_start", "scheduler_start", "scheduler_run_now"}
    found: dict[str, set[str]] = {}
    for path in (_REPO / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
                if name in names:
                    found.setdefault(path.relative_to(_REPO).as_posix(), set()).add(name)
    assert {k: v for k, v in found.items() if v - _OPENERS.get(k, set())} == {}


def test_the_popup_says_that_it_may_go_online_hours_later():
    js = read_static("app-diagnostics.js")
    consent = function_source(js, "_rrLater")
    assert "may go online hours after this press" in consent and "confirmIfOnline" in consent and "shadow: later" in consent
    for name in ("releaseRunStart", "releaseRunResume"):
        assert "await ensureOnline(what, _rrLater(what, t))" in function_source(js, name)
