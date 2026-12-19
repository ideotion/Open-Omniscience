"""Row 1026 (R1023): airplane mode, the Stop button and the end of the AI-install window stop a running AI install child.

An AI install downloads in a separate process (pip or uv, the Hugging Face snapshot, the Ollama script, the Ollama daemon's
pull) that the app's socket guard does not reach. Each step stopped only when the transport changed (R765); the audit measured
a child still downloading 4.5 s after the kill switch. Now going offline stops it exactly as a transport change does: the same
probe, the child's whole tree is ended, the step ends "Stopped: offline", and the answer that says "offline" waits until no child
the app started is still running. Every child here is a harmless Python loop.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import src.llm.install_transport as it
from tests.js_source_helper import function_source

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    from src.ingest import clear_kill_switch, egress_window

    monkeypatch.setattr(it, "_STOPPED_AT", {})
    monkeypatch.setattr(it, "_PROCS", {})
    monkeypatch.setattr(it, "_ACTIVE_PULLS", 0)
    monkeypatch.setattr(it, "_TERMINATE_WAIT_S", 2.0)
    monkeypatch.setattr("src.llm.pull_queue.get_pull_manager", lambda: type("M", (), {"stop_all": lambda self, n: False})())
    import src.safety.settings as settings

    st = settings.SafetySettings()
    monkeypatch.setattr(settings, "load_settings", lambda: st)
    clear_kill_switch()
    egress_window.close_window()
    yield
    clear_kill_switch()
    egress_window.close_window()


def _wait(pred, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie still answers signal 0; it no longer downloads
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return not fh.read().split(") ", 1)[1].startswith("Z")
    except OSError:
        return True


def test_the_install_watch_stops_offline_and_not_under_an_open_window():
    from src.ingest import activate_kill_switch, egress_window

    w = it.install_watch()
    assert w.stop_reason() is None
    activate_kill_switch()
    assert w.stop_reason() == "offline"
    assert it.note_for("offline") == it.AI_INSTALL_OFFLINE_NOTE
    assert it.note_for("offline", installer=True) == it.AI_INSTALLER_OFFLINE_NOTE
    # under the consented AI-install window an install may run while airplane mode is on...
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    w2 = it.install_watch()
    assert w2.stop_reason() is None
    # ...and closing that window stops it
    egress_window.close_window()
    assert w2.stop_reason() == "offline"


def test_a_plain_transport_watch_is_unchanged():
    """Other long downloads keep their own rules (they run in this process, behind the socket guard)."""
    from src.ingest import activate_kill_switch
    from src.safety.transport_watch import TransportWatch

    w = TransportWatch()
    activate_kill_switch()
    assert w.stop_reason() is None


_TREE = (
    "import subprocess, sys, time\n"
    "g = subprocess.Popen([sys.executable, '-c', 'import time\\nwhile True: time.sleep(0.05)'])\n"
    "print('grandchild', g.pid, flush=True)\n"
    "while True:\n"
    "    time.sleep(0.05)\n"
)


def test_going_offline_ends_the_child_and_everything_it_started():
    """A silent child (pip is silent for a whole wheel) and the helper it started both end: the runner's poll sees the stop."""
    import src.llm.vllm_lifecycle as vl
    from src.ingest import activate_kill_switch

    class Ctx:
        stopping = False
        _job = None

    stop = vl._stop_probe(Ctx())
    gen = vl._default_runner([sys.executable, "-c", _TREE], should_stop=stop)
    first = next(gen)
    while first == vl._HEARTBEAT:
        first = next(gen)
    grandchild = int(first.split()[1])
    (child,) = list(it._PROCS)
    assert _alive(child.pid) and _alive(grandchild)
    began = time.monotonic()
    activate_kill_switch()
    rest = list(gen)
    assert not any(line.startswith("__exit__") for line in rest)  # stopped, never reported as a finished step
    assert _wait(lambda: not _alive(grandchild)) and not _alive(child.pid)
    assert time.monotonic() - began < 15
    assert not it._PROCS


@pytest.mark.parametrize("kind", ["vllm-install", "vllm-model-download"])
def test_going_offline_cancels_a_running_vllm_job_and_its_status_says_offline(monkeypatch, kind):
    from src.api.llm import _with_stop_note
    from src.ingest import activate_kill_switch
    from src.jobs.background import BackgroundJob

    def worker(ctx):
        while not ctx.stopping:
            time.sleep(0.01)
        return {"state": "cancelled"}

    job = BackgroundJob(kind, "test", worker, cancellable=True)
    monkeypatch.setattr("src.jobs.background.get_job", lambda k: job if k == kind else None)
    job.start()
    assert _wait(lambda: job.status()["running"])
    activate_kill_switch()
    assert _wait(lambda: job.status()["state"] == "cancelled")
    st = _with_stop_note(job.status())
    assert st["stopped_note"] == it.AI_INSTALL_OFFLINE_NOTE


def test_a_running_pull_stops_reading_when_the_app_goes_offline(monkeypatch):
    from src.ingest import activate_kill_switch
    from src.llm.ollama import LLMUnavailable, OllamaClient

    class _Stream:
        closed = False

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.closed = True
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            for i in range(1000):
                yield f'{{"status": "pulling", "completed": {i}, "total": 1000}}'

    stream = _Stream()
    c = OllamaClient()
    monkeypatch.setattr(c._client, "stream", lambda *a, **k: stream)
    gen = c.pull("qwen2.5:3b")
    assert next(gen)["completed"] == 0
    activate_kill_switch()
    with pytest.raises(LLMUnavailable) as exc:
        next(gen)
    assert str(exc.value) == it.AI_INSTALL_OFFLINE_NOTE and stream.closed


@pytest.mark.skipif(sys.platform == "win32", reason="the Ollama installer is a POSIX shell script")
def test_the_installer_script_stops_offline_and_is_marked_unfinished(monkeypatch, tmp_path):
    import src.llm.installer as inst
    from src.ingest import activate_kill_switch

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    script = tmp_path / "install.sh"
    script.write_text("#!/bin/sh\necho start\nsleep 60\necho never\n", encoding="utf-8")
    monkeypatch.setattr(inst, "_validate_staged", lambda p: script)
    monkeypatch.setattr(inst, "_check_online", lambda: None)
    monkeypatch.setattr(inst, "_is_root", lambda: True)
    monkeypatch.setattr("src.jobs.background.get_job", lambda kind: None)
    gen = inst.run_installer(str(script))
    assert next(gen) == "start"
    activate_kill_switch()
    with pytest.raises(inst.InstallerUnavailable) as exc:
        list(gen)
    assert str(exc.value) == it.AI_INSTALLER_OFFLINE_NOTE
    assert it._interrupted_marker().exists()


def _network_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api.system import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _ended(proc) -> bool:
    """Whether ``proc`` has exited, read the way the offline answer reads it (``waitid`` without reaping), never through
    ``Popen.poll``, which returns None while another thread is in ``wait()``."""
    if proc.returncode is not None:
        return True
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return proc.poll() is not None  # Windows: poll takes no lock there
    try:
        return waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True  # already reaped by the stop's thread: it had ended


def test_the_offline_answer_comes_only_once_the_child_has_ended(monkeypatch):
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    monkeypatch.setattr("src.jobs.background.get_job", lambda kind: None)
    child = subprocess.Popen([sys.executable, "-c", "import time\nwhile True: time.sleep(0.05)"])  # noqa: S603
    it.register_child(child, group=False)
    try:
        r = _network_client().post("/api/system/network", json={"online": False})
        assert r.status_code == 200 and r.json()["online"] is False
        assert "ai_install_still_running" not in r.json()
        # Ended before the answer was sent. Row 1145: not child.poll(), which answers None without looking while the stop's
        # own thread is inside child.wait() (Popen holds its wait lock there), so it read a child that had ended as running.
        assert _ended(child)
    finally:
        if child.poll() is None:
            child.kill()
        it.unregister_child(child)


def test_the_offline_answer_says_so_when_an_install_has_not_stopped(monkeypatch):
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    monkeypatch.setattr(it, "installs_running", lambda: ["vllm-install"])
    real = it.wait_installs_stopped
    monkeypatch.setattr(it, "wait_installs_stopped", lambda timeout=20.0: real(0.3))
    r = _network_client().post("/api/system/network", json={"online": False})
    assert r.json() == {"online": False, "ai_install_still_running": True}


def test_closing_the_window_while_offline_stops_the_install(monkeypatch):
    from src.ingest import activate_kill_switch

    called: list[str] = []
    monkeypatch.setattr(it, "stop_running_installs", lambda reason="protected": called.append(reason) or [])
    activate_kill_switch()
    called.clear()  # going offline already asked once; the close must ask again
    r = _network_client().post("/api/system/egress-window", json={"open": False})
    assert r.status_code == 200 and called == ["offline"]


def test_the_page_names_an_install_that_has_not_stopped_and_every_note_is_translated():
    import json

    js = (_ROOT / "src" / "static" / "app-core.js").read_text(encoding="utf-8")
    msg = ("Offline for this app, but the AI install it started has not stopped yet: it may still be downloading. "
           "Check the task manager.")
    assert "r.ai_install_still_running" in js and msg in js
    for lang in ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh"):
        data = json.loads((_ROOT / "src" / "static" / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
        for key in (it.AI_INSTALL_OFFLINE_NOTE, it.AI_INSTALLER_OFFLINE_NOTE, msg):
            assert data.get(key), (lang, key[:40])


@pytest.mark.skipif(sys.platform == "win32", reason="the Ollama installer is a POSIX shell script")
def test_an_installer_that_ignores_the_stop_is_waited_for_before_the_offline_answer(monkeypatch, tmp_path):
    """Security read B: the script was unregistered before it was ended, so the offline answer could come while it ran."""
    import threading

    import src.llm.installer as inst

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    script = tmp_path / "install.sh"
    script.write_text("#!/bin/sh\ntrap '' TERM\necho start\nwhile :; do sleep 0.05; done\n", encoding="utf-8")
    monkeypatch.setattr(inst, "_validate_staged", lambda p: script)
    monkeypatch.setattr(inst, "_check_online", lambda: None)
    monkeypatch.setattr(inst, "_is_root", lambda: True)
    monkeypatch.setattr("src.jobs.background.get_job", lambda kind: None)
    gen = inst.run_installer(str(script))
    assert next(gen) == "start"
    (proc,) = list(it._PROCS)

    def drain():
        with pytest.raises(inst.InstallerUnavailable):
            list(gen)

    t = threading.Thread(target=drain)
    t.start()
    r = _network_client().post("/api/system/network", json={"online": False})
    t.join(20)
    assert r.json()["online"] is False
    # either the script was gone before the answer, or the answer says it was not
    assert proc.poll() is not None or r.json().get("ai_install_still_running") is True


def test_a_direct_pull_keeps_the_install_window_open():
    """Security read B: the idle reap did not count a pull on the direct route, and closing the window now stops it."""
    from src.ingest import egress_window

    assert egress_window._default_is_busy() is False
    it.pull_started()
    try:
        assert egress_window._default_is_busy() is True
    finally:
        it.pull_ended()


@pytest.mark.parametrize("route", ["scheduler", "jobs"])
def test_the_stop_button_answer_also_waits_and_says_so(monkeypatch, route):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(it, "installs_running", lambda: ["vllm-install"])
    real = it.wait_installs_stopped
    monkeypatch.setattr(it, "wait_installs_stopped", lambda timeout=20.0: real(0.3))
    app = FastAPI()
    if route == "scheduler":
        from src.api.scheduler import router

        app.include_router(router)
        r = TestClient(app).post("/api/scheduler/stop")
    else:
        from src.api.jobs import router

        app.include_router(router)
        r = TestClient(app).post("/api/jobs/collect:current/cancel")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ai_install_still_running"] is True
    if route == "jobs":
        assert body["detail"] == it.AI_INSTALL_STILL_RUNNING


def test_a_vllm_child_is_recorded_under_its_own_kind():
    child = subprocess.Popen([sys.executable, "-c", "import time\nwhile True: time.sleep(0.05)"])  # noqa: S603
    it.register_child(child, group=False, kind="vllm-child")
    try:
        assert it.installs_running() == ["vllm-child"]
        assert "ollama-installer" not in it.stop_running_installs("offline")
        assert "ollama-installer" not in it._STOPPED_AT
        assert _wait(lambda: child.poll() is not None)
    finally:
        if child.poll() is None:
            child.kill()
        it.unregister_child(child)


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")
def test_a_reaped_child_is_never_signalled_as_a_group(monkeypatch):
    """Security read A: a group whose leader was already reaped may carry a pid given to another process."""
    import signal as _signal

    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)  # noqa: S603
    child.wait()
    sent: list = []
    monkeypatch.setattr(it, "_signal", lambda proc, sig, group: sent.append(sig))
    it._terminate(child, group=True)
    assert sent == [] and child.returncode is not None
    assert _signal.SIGTERM  # the module is real; nothing was sent


def test_the_windows_tree_kill_names_the_system_copy():
    src = (_ROOT / "src" / "llm" / "install_transport.py").read_text(encoding="utf-8")
    assert '"System32", "taskkill.exe"' in src and '["taskkill",' not in src


def test_with_nothing_running_going_offline_wakes_nothing(monkeypatch):
    """Boot, unlock and a panic engage the kill switch too: with no install going there is nothing to stop or to wake."""
    import src.safety.transport_watch as tw

    bumped: list[int] = []
    monkeypatch.setattr(tw, "bump", lambda: bumped.append(1))
    monkeypatch.setattr("src.jobs.background.get_job", lambda kind: None)
    monkeypatch.setattr(it, "_PROCS", {})
    monkeypatch.setattr(it, "_ACTIVE_PULLS", 0)
    monkeypatch.delitem(sys.modules, "src.llm.pull_queue", raising=False)
    assert it.stop_running_installs("offline") == []
    assert bumped == []


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="looking at an exit without reaping needs waitid")
def test_an_ended_child_is_looked_at_without_being_reaped_then_reaped_once():
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], start_new_session=True)
    it.register_child(proc, group=True, kind="ollama-installer")
    try:
        assert _wait(lambda: it.peek_exit(proc) is not None)
        assert it.peek_exit(proc) == 3
        assert proc.returncode is None  # not reaped: its group id cannot have been handed on
        assert it.wait_child(proc) == 3
    finally:
        it.unregister_child(proc)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_two_stops_end_one_child_once(monkeypatch):
    calls: list[object] = []
    real = it._terminate

    def counting(proc, *, group=False):
        calls.append(proc)
        time.sleep(0.3)  # the second stop arrives while the first is still ending it
        real(proc, group=group)

    monkeypatch.setattr(it, "_terminate", counting)
    monkeypatch.setattr("src.jobs.background.get_job", lambda kind: None)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    it.register_child(proc, group=True, kind="ollama-installer")
    try:
        it.stop_running_installs("offline")
        it.stop_running_installs("offline")
        assert _wait(lambda: proc.returncode is not None or not _alive(proc.pid))
        assert calls.count(proc) == 1
    finally:
        it.unregister_child(proc)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_closing_the_install_window_says_what_happened_to_running_steps():
    js = (Path(__file__).resolve().parents[1] / "src/static/app-core.js").read_text(encoding="utf-8")
    body = function_source(js, "closeEgressWindow")
    assert "st.ai_install_still_running" in body and "st.ai_installs_stopped" in body


def test_a_covered_install_is_not_stopped_by_the_window_reaching_its_deadline(monkeypatch):
    """Final Opus read: a window that only times out mid-download changed nothing the operator did, so the install it covered
    when it started goes on; a window closed on purpose still stops it."""
    from src.ingest import activate_kill_switch, egress_window

    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    w = it.install_watch()
    assert w.stop_reason() is None
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120  # past the deadline: the window is gone
    assert not egress_window.window_open(egress_window.PURPOSE_AI_INSTALL)
    assert w.stop_reason() is None
    assert it.install_watch().stop_reason() == "offline"  # a NEW install is refused as before
    egress_window.close_window()  # the operator's close
    assert w.stop_reason() == "offline"


def test_the_app_ends_the_install_children_it_still_holds_when_it_exits():
    """A child leading its own group no longer gets the terminal's Ctrl-C: the exit handler ends it and what it started."""
    import subprocess

    kw = {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
    try:
        it.register_child(proc, group=True, kind="vllm-install")
        assert it._AT_EXIT
        it._stop_children_at_exit()
        assert _wait(lambda: proc.poll() is not None)
    finally:
        it.unregister_child(proc)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_past_the_deadline_the_running_install_is_shown_logged_and_stoppable(monkeypatch):
    """R1050 (3)-(5): the window reached its deadline while the install it covered still downloads: the status says so (never
    just "closed"), a NEW step is refused with the deadline named, the timeline records it running past the deadline and its
    end, and Close/Stop ends it like any explicit close."""
    from src.ingest import activate_kill_switch, egress_window
    from src.monitoring import session_history

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(session_history, "record_event", lambda ev, **f: events.append((ev, f)))
    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    w = it.install_watch()
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120
    egress_window.reap_idle(is_busy=lambda: True)
    st = egress_window.status()
    assert st["open"] is False and st["past_deadline"] is True and st["purpose"] == egress_window.PURPOSE_AI_INSTALL
    assert w.stop_reason() is None
    assert it.past_deadline_or("plain") == it.PAST_DEADLINE_REFUSAL
    assert [(e, f["phase"]) for e, f in events] == [("ai-install-past-deadline", "running")]
    assert events[0][1]["deadline_at"] and events[0][1]["running_since"]
    egress_window.close_window()  # the bar's Stop
    assert w.stop_reason() == "offline"
    assert "past_deadline" not in egress_window.status()
    assert events[-1][1]["phase"] == "ended" and events[-1][1]["how"] == "closed" and events[-1][1]["ended_at"]
    assert it.past_deadline_or("plain") == "plain"


def test_past_the_deadline_state_ends_when_the_install_finishes(monkeypatch):
    from src.ingest import activate_kill_switch, egress_window
    from src.monitoring import session_history

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(session_history, "record_event", lambda ev, **f: events.append((ev, f)))
    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120
    egress_window.reap_idle(is_busy=lambda: True)
    egress_window.reap_idle(is_busy=lambda: False)
    assert not egress_window.past_deadline() and "past_deadline" not in egress_window.status()
    assert [f["phase"] for _e, f in events] == ["running", "ended"] and events[-1][1]["how"] == "finished"


def test_a_window_that_expires_with_nothing_running_leaves_no_past_deadline_state(monkeypatch):
    from src.ingest import activate_kill_switch, egress_window

    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120
    assert egress_window.reap_idle(is_busy=lambda: False) is True
    assert not egress_window.past_deadline() and "past_deadline" not in egress_window.status()


def test_before_the_reaper_looks_an_expired_window_never_claims_a_download_ran(monkeypatch):
    """Final read: the deadline passes with nothing running and the reaper has not looked yet; a refused new step must not
    say a download that had already started was allowed to finish."""
    from src.ingest import activate_kill_switch, egress_window
    from src.llm import install_transport as it

    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120
    assert not egress_window.window_open(egress_window.PURPOSE_AI_INSTALL)  # the expiry itself, no reap
    assert not egress_window.past_deadline()
    assert it.past_deadline_or("plain") == "plain"
    egress_window.reap_idle(is_busy=lambda: False)


def test_a_live_installer_child_alone_keeps_the_past_deadline_state(monkeypatch):
    """Security reads: the Ollama installer script counts as busy only through a hold, which goes with the window at its
    deadline; a live registered child is install work by itself, so the download is still shown and logged."""
    import subprocess

    from src.ingest import activate_kill_switch, egress_window
    from src.monitoring import session_history

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(session_history, "record_event", lambda ev, **f: events.append((ev, f)))
    monkeypatch.setattr("src.jobs.background.all_job_statuses", lambda: [])
    monkeypatch.setattr("src.jobs.background.get_job", lambda kind: None)
    monkeypatch.setattr("src.llm.pull_queue.get_pull_manager",
                        lambda: type("M", (), {"status": lambda self: {}, "stop_all": lambda self, n: False})())
    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        it.register_child(proc, kind="ollama-installer")
        clock = [egress_window._now()]
        monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
        clock[0] += 120
        egress_window.reap_idle()
        assert egress_window.status().get("past_deadline") is True
        assert [f["phase"] for _e, f in events] == ["running"]
    finally:
        it.unregister_child(proc)
        proc.kill()
        proc.wait()
    egress_window.reap_idle()
    assert "past_deadline" not in egress_window.status()
    assert [f["phase"] for _e, f in events] == ["running", "ended"]


def test_online_a_window_reaching_its_deadline_shows_nothing_held_back(monkeypatch):
    from src.ingest import egress_window

    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120
    egress_window.reap_idle(is_busy=lambda: True)
    assert "past_deadline" not in egress_window.status() and not egress_window.past_deadline()


def test_a_new_window_ends_the_past_deadline_record(monkeypatch):
    from src.ingest import activate_kill_switch, egress_window
    from src.monitoring import session_history

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(session_history, "record_event", lambda ev, **f: events.append((ev, f)))
    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120
    egress_window.reap_idle(is_busy=lambda: True)
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    assert [(f["phase"], f.get("how")) for _e, f in events] == [("running", None), ("ended", "replaced")]


def test_past_the_deadline_a_new_vllm_step_is_refused_before_it_spawns(monkeypatch):
    """Security read B: the job's watch lets the step already running finish; the NEXT step (uv after pip) never starts."""
    import src.llm.vllm_lifecycle as vl
    from src.ingest import activate_kill_switch, egress_window

    activate_kill_switch()
    egress_window.open_window(egress_window.PURPOSE_AI_INSTALL, ttl_s=60)
    clock = [egress_window._now()]
    monkeypatch.setattr(egress_window, "_now", lambda: clock[0])
    clock[0] += 120
    egress_window.reap_idle(is_busy=lambda: True)
    spawned: list = []
    monkeypatch.setattr(vl.subprocess, "Popen", lambda *a, **k: spawned.append(a) or (_ for _ in ()).throw(AssertionError))
    with pytest.raises(vl.VllmLifecycleError) as err:
        next(vl._default_runner([sys.executable, "-c", "pass"], should_stop=lambda: False))
    assert str(err.value) == it.PAST_DEADLINE_REFUSAL and spawned == []
