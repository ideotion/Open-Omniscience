"""The launcher window's terminal panel (R600) and what it may never do (R601).

src/tui/panel.py shows the app's state while no browser is open and offers Open UI / Pause collection / Stop app. These tests pin the
parts that are promises rather than layout: it talks to loopback only, it never goes online or resumes collection, it never asks for
the passphrase, Stop needs a yes typed with another key, it never calls os.kill on Windows, and the launcher's stop paths are unchanged with it
running (a TERM to the launcher still stops the server at once; the server's exit status is still the launcher's).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import random
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.tui import panel as P
from tests.locale_forms import load_locale
from tests.os_scope import scope_os

REPO = Path(__file__).resolve().parents[1]
SRC = (REPO / "src" / "tui" / "panel.py").read_text(encoding="utf-8")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the launcher is a bash script; the pty is POSIX")


# --------------------------------------------------------------------------- the promises, read in the source


def test_the_host_is_loopback_and_cannot_be_configured():
    assert P.HOST == "127.0.0.1"
    # no --host option, no environment variable naming a host
    assert "--host" not in SRC and "OO_HOST" not in SRC
    with pytest.raises(SystemExit):
        P.main(["--host", "example.org"])


def test_it_never_goes_online_or_resumes_collection_r601():
    for path in ("/api/scheduler/start", "/api/scheduler/run-now", "/api/system/network", "/api/system/unlock"):
        assert path not in SRC, path
    posts = set(re.findall(r'fetch\(port, "(?:POST|PUT|DELETE|PATCH)",\s*([^,]+),', SRC))
    assert posts == {'"/api/scheduler/stop"', '"/api/system/shutdown"', '"/api/scheduler/config"', "where"}, posts
    # what a job's control may send (R1255): the job's own cancel and resume, and the two download queues' order
    assert set(re.findall(r"^\s+post\(([^,]+),", SRC, re.M)) == {'f"/api/jobs/{job_id}/cancel"', 'f"/api/jobs/{job_id}/resume"', "_REORDER[job.kind]"}
    assert set(P._REORDER.values()) == {"/api/jobs/dumps/reorder", "/api/jobs/osm/reorder"}
    assert "/api/jobs/queue/resume" not in SRC, "a held queue is resumed in the browser, whose button names the transport (R772)"
    assert not re.search(r"/api/(llm|ai)/(?!health|interface-language)", SRC), "no engine start or stop, no model download"


def test_it_never_asks_for_the_passphrase():
    assert "getpass" not in SRC
    assert "input(" not in SRC
    assert "passphrase" not in SRC.lower().split('"""', 2)[2]  # outside the module docstring, the word never appears


def test_open_ui_only_ever_opens_the_apps_own_address(monkeypatch):
    seen = {}

    def fake_wrapper(fn, session):
        seen["url"] = session.url
        return 0

    monkeypatch.setattr(P.signal, "signal", lambda *a: None)  # main() installs handlers; never in the pytest process
    monkeypatch.setattr(P.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(P.sys.stdout, "isatty", lambda: True, raising=False)
    if P.curses is None:
        pytest.skip("no curses here")
    monkeypatch.setattr(P.curses, "wrapper", fake_wrapper)
    P.main(["--port", "8123", "--url", "http://evil.example/"])
    assert seen["url"] == "http://127.0.0.1:8123/"
    P.main(["--port", "8123", "--url", "http://127.0.0.1:8123/"])
    assert seen["url"] == "http://127.0.0.1:8123/"
    for bad in ("http://127.0.0.1:8000@evil.example/", "https://127.0.0.1:8000/", "http://127.0.0.1.evil.example:80/", "file:///etc/passwd"):
        assert P.loopback_url(bad, 8000) == "http://127.0.0.1:8000/", bad
    # only a literal loopback address: "localhost" is whatever the hosts file says it is
    assert P.loopback_url("http://localhost:8001/", 8000) == "http://127.0.0.1:8000/"
    assert P.loopback_url("http://[::1]:8001/", 8000) == "http://[::1]:8001/"


def test_the_browser_the_panel_starts_never_inherits_the_passphrase(monkeypatch):
    seen = {}

    def fake_popen(cmd, **kw):
        seen.update(kw, cmd=cmd)

    monkeypatch.setattr(P, "IS_WINDOWS", False)
    monkeypatch.setattr(P.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(P.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("OO_DB_PASSPHRASE", "never-in-a-child")
    monkeypatch.setenv("OO_PANEL_TEST_KEEP", "1")
    assert P.open_ui("http://127.0.0.1:8000/")
    assert seen["cmd"][-1] == "http://127.0.0.1:8000/"
    assert "OO_DB_PASSPHRASE" not in seen["env"] and seen["env"]["OO_PANEL_TEST_KEEP"] == "1"
    assert not set(seen["env"]) & set(P.HELD_ENV_VARS)


def test_main_drops_every_held_secret_from_its_own_environment_before_anything_else(monkeypatch):
    """Security read, 8 Nov: on Windows os.startfile cannot be handed an env, so the browser it starts inherits the panel's. The
    panel never needs the held variables, so main() drops them from its own environment first, on every platform."""
    for name in P.HELD_ENV_VARS:
        monkeypatch.setenv(name, "never-in-a-child")
    monkeypatch.setattr(P.signal, "signal", lambda *a: None)
    monkeypatch.setattr(P.sys.stdin, "isatty", lambda: False, raising=False)  # main() returns 3 right after the arguments
    P.main(["--port", "8123"])
    assert not set(P.HELD_ENV_VARS) & set(os.environ)


def test_silence_never_ends_a_panel_whose_server_is_pinned_r658():
    """R658 (field report 11 Nov, "the UI disappeared after some time"): a quiet server closed the panel after 20 s on Windows and
    5 min elsewhere. Silence is now shown, never acted on, except where the server's identity cannot be pinned (a pid with no psutil),
    where a pid reused by another program would otherwise hold the panel and launch.sh's wait up for ever (security read, 8 Nov)."""
    t0 = 1000.0
    assert not P.server_silent_too_long(None, ever=True, now=t0 + 10**6, last_ok=t0, started=0), "no pid: never ends on silence"
    assert not P.server_silent_too_long(123, ever=True, now=t0 + P.GONE_WITH_PID_S - 1, last_ok=t0, started=0)
    assert P.server_silent_too_long(123, ever=True, now=t0 + P.GONE_WITH_PID_S + 1, last_ok=t0, started=0)
    assert not P.server_silent_too_long(123, ever=False, now=P.NEVER_ANSWERED_WITH_PID_S - 1, last_ok=0, started=0)
    assert P.server_silent_too_long(123, ever=False, now=P.NEVER_ANSWERED_WITH_PID_S + 1, last_ok=0, started=0)
    # and run() consults it only for an unpinned server
    assert "not session.server.pinned and server_silent_too_long(" in SRC
    code = SRC.split('"""', 2)[2]  # outside the module docstring, which tells the story of the three
    for gone in ("GONE_AFTER_S", "NEVER_ANSWERED_S ", "Close panel", '"quit"'):
        assert gone not in code, gone


def test_a_panel_ended_by_silence_says_so_instead_of_vanishing(monkeypatch, capsys):
    """Security read, 8 Nov: the silence path exited 0 with nothing printed, which reads as a crash."""
    if P.curses is None:
        pytest.skip("no curses here")
    monkeypatch.setattr(P.signal, "signal", lambda *a: None)
    monkeypatch.setattr(P.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(P.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(P.curses, "wrapper", lambda *a: P.SILENT_EXIT)
    assert P.main(["--port", "8123", "--server-pid", str(os.getpid())]) == P.SILENT_EXIT
    out = capsys.readouterr().out
    assert "has not answered" in out and "http://127.0.0.1:8123/" in out


# --------------------------------------------------------------------------- the actions


class _Fetch:
    def __init__(self, answers=None):
        self.calls: list[tuple[str, str, object]] = []
        self.answers = answers or {}

    def __call__(self, port, method, path, body=None, timeout=3.0):
        self.calls.append((method, path, body))
        return self.answers.get(path, {"ok": True})


def _snap(**kw):
    s = P.Snapshot(reachable=True, version="0.5.0", lock_state="unlocked-encrypted", at_rest_claim="encrypted", online=True,
                   collecting=True, jobs_known=True)
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_stop_asks_and_only_a_yes_answers():
    f = _Fetch()
    st = P.PanelState()
    snap = _snap(jobs=[P.Job("backup-volumes", "Volume backup", "running", percent=40.0)])
    P.do_action("confirm", st, snap, 8000, "u", 99.0, fetch=f)
    assert f.calls == [], "a yes to nothing"
    for n in range(40):  # the control itself only ever asks, however often and however late it comes again
        P.do_action("stop", st, snap, 8000, "u", 100.0 + n * 0.4, fetch=f)
        assert f.calls == [] and st.stop_confirm_until > 100.0 + n * 0.4
    lines, _ = P.build_screen(snap, 200, st, "u", 116.0, windows=False)
    assert any("These jobs end: Volume backup" in t and "Type y to confirm" in t for t, _ in lines)
    P.do_action("confirm", st, snap, 8000, "u", 117.0, fetch=f)
    assert f.calls == [("POST", "/api/system/shutdown", {"confirm": True})]
    # a question that expired, or that another action withdrew, is not answered any more
    f2, st2 = _Fetch(), P.PanelState()
    P.do_action("stop", st2, snap, 8000, "u", 0.0, fetch=f2)
    P.do_action("confirm", st2, snap, 8000, "u", 0.0 + P.STOP_CONFIRM_S + 1, fetch=f2)
    assert f2.calls == []
    f3, st3 = _Fetch(), P.PanelState()
    P.do_action("stop", st3, snap, 8000, "u", 0.0, fetch=f3)
    P.do_action("open", st3, snap, 8000, "u", 1.0, fetch=f3, opener=lambda u: True)
    P.do_action("confirm", st3, snap, 8000, "u", 2.0, fetch=f3)
    assert f3.calls == []


def test_a_stop_refused_because_an_erase_or_an_overwrite_runs_does_not_advise_to_kill_the_app():
    st = P.PanelState()
    P.do_action("stop", st, _snap(), 8000, "u", 100.0)
    P.do_action("confirm", st, _snap(), 8000, "u", 102.0, fetch=lambda *_a, **_k: {"_error": 409})
    said = " ".join(t for t, _ in P.build_screen(_snap(), 200, st, "u", 103.0, windows=False)[0])
    assert "Stop it when that has finished." in said and "Ctrl-C to stop the app" not in said and not st.stop_sent


def test_the_yes_is_a_key_that_asks_nothing():
    assert P.CONFIRM_KEY not in P.KEYS and len(P.CONFIRM_KEY) == 1
    src = inspect.getsource(P.run)
    assert "curses.flushinp()" in src, "keys typed into a screen frozen by a slow read are dropped"
    assert "curses.resize_term(0, 0)" in src, "PDCurses applies a resize only through resize_term"


def test_pause_posts_the_scheduler_stop_and_says_how_to_resume():
    f = _Fetch()
    st = P.PanelState()
    P.do_action("pause", st, _snap(), 8000, "u", 0.0, fetch=f)
    assert f.calls == [("POST", "/api/scheduler/stop", {})]
    assert "open the UI" in st.notice and "asks before going online" in st.notice


def test_pause_is_offered_only_while_there_is_something_to_pause():
    on = {b.action for b in P.buttons_for(_snap(), windows=False)}
    off = {b.action for b in P.buttons_for(_snap(online=False, collecting=False), windows=False)}
    assert "pause" in on and "pause" not in off
    assert {"open", "stop", "log"} <= off and "quit" not in off


def test_keys_and_clicks_map_to_the_offered_buttons_only():
    lines, btns = P.build_screen(_snap(online=False, collecting=False), 120, P.PanelState(), "u", 0.0, windows=False)
    assert P.key_action(ord("o"), btns) == "open"
    assert P.key_action(ord("P"), btns) == "other"  # pause is not offered here
    assert P.key_action(ord("x"), btns) == "other"
    stop = next(b for b in btns if b.action == "stop")
    assert P.key_action(0, btns, (stop.col + 2, stop.row)) == "stop"
    assert P.key_action(0, btns, (stop.col + 2, stop.row + 5)) == "other"  # a click beside the buttons
    # buttons do not overlap and fit the width
    spans = sorted((b.row, b.col, b.col + b.width) for b in btns)
    for (r1, _, e1), (r2, s2, _) in zip(spans, spans[1:], strict=False):
        assert r1 != r2 or e1 <= s2


def test_buttons_wrap_on_a_narrow_terminal():
    _, btns = P.build_screen(_snap(), 40, P.PanelState(), "u", 0.0, windows=False)
    assert len({b.row for b in btns}) > 1
    assert all(b.col + b.width <= 40 for b in btns)


# --------------------------------------------------------------------------- what the screen says


def test_a_locked_app_says_how_to_unlock_and_offers_no_passphrase_field():
    lines, btns = P.build_screen(_snap(locked=True, lock_state="locked"), 200, P.PanelState(), "u", 0.0, windows=False)
    text = "\n".join(t for t, _ in lines)
    assert "Locked: open the UI to unlock" in text
    assert "passphrase" not in text.lower()
    assert {b.action for b in btns} >= {"open"}


def test_the_header_says_what_runs_now_and_the_log_says_what_happened():
    snap = _snap(jobs=[P.Job("wiki-dump", "frwiki articles", "running", percent=12.5, id="dump:fr"),
                       P.Job("osm-map", "Belgium", "queued", id="osm:be"),
                       P.Job("import", "Import", "running", done=40, total=100, unit="articles", id="import:1"),
                       P.Job("fetch", "lemonde.fr", "running", id="fetch:current")])
    log = P.ActivityLog()
    for text, style in P.Watcher().observe(snap, 0.0):
        log.add(text, style)
    lines, _ = P.build_screen(snap, 200, P.PanelState(), "u", 0.0, log=log, windows=False)
    text = "\n".join(t for t, _ in lines)
    assert "Now: 2 running, 1 queued" in text
    head = text.split(" Activity ")[0]
    assert re.search(r"frwiki articles +\[#-{15}\]  12 %", head), head
    assert re.search(r"Import +\[######-{10}\]  40 %  40 / 100 articles", head), head
    assert re.search(r"Belgium +queued", head), head
    assert "fetching lemonde.fr" in text
    assert "Under way: frwiki articles [running]" in text and "Under way: Belgium [queued]" in text
    assert "Collection is running" in text and "Network: online." in text and "Unlocked (encrypted)." in text
    assert "lemonde.fr" not in "\n".join(ln.text for ln in log.lines), "the fetch in flight changes every second: header only"
    assert "You can close the browser" in text
    assert "Closing this window stops the app" in text


def test_windows_is_one_window_whose_closing_stops_the_app_and_has_no_log_view():
    """R658: the panel runs in the launcher's own window there now (launch_server.ps1), so closing it stops the app, as on Linux."""
    lines, btns = P.build_screen(_snap(), 200, P.PanelState(), "u", 0.0, windows=True)
    assert any("Closing this window stops the app" in t for t, _ in lines)
    assert not any("does NOT stop the app" in t for t, _ in lines)
    assert "log" not in {b.action for b in btns}
    # without a server to watch (run by hand), it says the app is left running
    lines, _ = P.build_screen(_snap(), 200, P.PanelState(), "u", 0.0, windows=True, watched=False)
    assert any("the app keeps running" in t for t, _ in lines)


def test_an_unreachable_app_reads_as_starting_then_as_not_answering():
    s = P.Snapshot()
    a, _ = P.build_screen(s, 200, P.PanelState(), "u", 0.0, starting=True, windows=False)
    b, _ = P.build_screen(s, 200, P.PanelState(), "u", 0.0, starting=False, windows=False)
    assert any("Starting" in t for t, _ in a)
    assert any("not answering" in t for t, _ in b)


def test_every_line_fits_the_width():
    lines, _ = P.build_screen(_snap(jobs=[P.Job("x", "y" * 300, "running")]), 50, P.PanelState(), "u", 0.0, windows=False)
    assert all(len(t) <= 49 for t, _ in lines)


def test_take_snapshot_tolerates_each_read_failing_on_its_own():
    f = _Fetch({
        "/api/health": {"version": "0.5.0"},
        "/api/system/lock-state": None,
        "/api/system/vitals": {"_error": 500},
        "/api/scheduler/status": {"online": False, "running": False},
        "/api/jobs": {"jobs": [{"kind": "collect", "label": "collection loop (idle)", "state": "scheduled", "progress": None}, "junk"]},
    })
    s = P.take_snapshot(1, fetch=f)
    assert s.reachable and s.version == "0.5.0" and s.lock_state == ""
    assert s.rss_bytes is None and s.online is False
    assert [j.label for j in s.jobs] == ["collection loop (idle)"]
    assert not P.take_snapshot(1, fetch=_Fetch({"/api/health": None})).reachable


# --------------------------------------------------------------------------- the platform rules


def test_pid_alive_never_calls_os_kill_on_windows(monkeypatch):
    def boom(*a):
        raise AssertionError("os.kill on Windows terminates the process")

    monkeypatch.setattr(P, "IS_WINDOWS", True)
    scope_os(monkeypatch, P, kill=boom)
    assert P.pid_alive(os.getpid()) in (True, False)
    assert P.pid_alive(None) is True


@posix_only
def test_pid_alive_on_posix():
    assert P.pid_alive(os.getpid())
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    assert not P.pid_alive(p.pid)


# --------------------------------------------------------------------------- the HTTP client, against a real loopback server


class _H(BaseHTTPRequestHandler):
    seen: list[dict] = []
    lang: str | None = None  # what /api/ai/interface-language answers (R665)

    def log_message(self, *a):
        pass

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        _H.seen.append({"m": "GET", "p": self.path, "h": dict(self.headers)})
        answers = {
            "/api/health": {"status": "healthy", "version": "9.9.9"},
            "/api/system/lock-state": {"state": "unlocked-encrypted", "locked": False},
            "/api/system/vitals": {"uptime_s": 4000, "process": {"rss_bytes": 812_000_000, "cpu_percent": 3.5}},
            "/api/scheduler/status": {"online": True, "running": True, "active": True, "phase": "collecting"},
            "/api/jobs": {"jobs": [{"kind": "collect", "label": "collection pass", "state": "running", "progress": None}]},
            "/api/ai/interface-language": {"lang": _H.lang},
        }
        if self.path in answers:
            self._reply(200, answers[self.path])
        else:
            self._reply(404, {"detail": "no"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _H.seen.append({"m": "POST", "p": self.path, "h": dict(self.headers), "b": self.rfile.read(n)})
        self._reply(200, {"ok": True})


@pytest.fixture
def server():
    _H.seen = []
    _H.lang = None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_api_sends_json_with_its_content_type_and_no_origin(server):
    assert P.api(server, "POST", "/api/scheduler/stop", {}) == {"ok": True}
    post = _H.seen[-1]
    hdr = {k.lower(): v for k, v in post["h"].items()}
    assert hdr["content-type"] == "application/json"
    assert "origin" not in hdr and "referer" not in hdr
    assert P.api(server, "GET", "/nope") == {"_error": 404}


def test_api_returns_none_when_nothing_listens():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert P.api(port, "GET", "/api/health", timeout=1.0) is None


def test_take_snapshot_against_a_real_server(server):
    s = P.take_snapshot(server)
    assert s.reachable and s.version == "9.9.9" and s.collecting and s.online
    assert s.rss_bytes == 812_000_000 and s.uptime_s == 4000
    assert [j.label for j in s.running] == ["collection pass"]


# --------------------------------------------------------------------------- the real curses screen in a pty


def _read_until(fd: int, needle: bytes, secs: float) -> bytes:
    buf = b""
    end = time.monotonic() + secs
    while time.monotonic() < end and needle not in buf:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                buf += os.read(fd, 65536)
            except OSError:
                break
    return buf


def _wait_reading(proc: subprocess.Popen, master: int, secs: float) -> tuple[int, bytes]:
    """``proc.wait(secs)`` that keeps reading the terminal meanwhile; returns (exit code, what was read).

    A pty holds little (about a kilobyte on macOS, far more on Linux), and a process that writes to a full one blocks: the curses
    teardown and the launcher's last lines then wait on a reader that is itself waiting for the exit, and the wait runs out. Every
    real-panel and launcher test went red that way on macOS shard 3 once its hang was gone (row 95's follow-up). Raises
    ``TimeoutExpired`` like ``wait`` when the process outlives ``secs``.
    """
    buf = b""
    end = time.monotonic() + secs
    while proc.poll() is None:
        left = end - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, secs)
        try:
            if select.select([master], [], [], min(0.1, left))[0]:
                chunk = os.read(master, 65536)
                if not chunk:  # macOS: the end of the terminal; nothing more to read, so just wait
                    return proc.wait(timeout=max(0.0, end - time.monotonic())), buf
                buf += chunk
        except OSError:  # Linux: EIO once every writer closed the terminal
            return proc.wait(timeout=max(0.0, end - time.monotonic())), buf
    return proc.returncode, buf


@posix_only
def test_a_writer_that_fills_the_terminal_ends_under_the_reading_wait_and_not_under_a_plain_one():
    """The mechanism behind _wait_reading, shown where every platform shows it: 1 MB is more than any pty holds, so the writer
    blocks until someone reads. A plain wait runs out; the reading wait sees it end."""
    import pty

    def start():
        master, slave = pty.openpty()
        proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdout.write('x' * 1_000_000); sys.stdout.flush()"],
                                stdin=subprocess.DEVNULL, stdout=slave, stderr=subprocess.DEVNULL, start_new_session=True)
        os.close(slave)
        return proc, master

    proc, master = start()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
    finally:
        proc.kill()
        proc.wait()
        os.close(master)
    proc, master = start()
    try:
        rc, out = _wait_reading(proc, master, 30)
        assert rc == 0 and len(out) >= 100_000
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_the_real_panel_draws_its_log_and_no_key_closes_it(server):
    """R658: there is no close button and no close key; the panel ends with its server or on a signal."""
    import pty

    master, slave = pty.openpty()
    env = dict(os.environ, TERM="xterm-256color", PYTHONPATH=str(REPO), OO_PANEL_LANG="en")
    proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(server), "--server-pid", str(os.getpid())],
                            cwd=str(REPO), env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        out = _read_until(master, b"Collection is running", 20)
        out += _read_until(master, b"Stop app", 10)
        assert b"Stop app" in out and b"Open UI" in out and b"Activity" in out, out[-2000:]
        for key in (b"q", b"Q", b"x", b"\x1b"):
            os.write(master, key)
        time.sleep(1.0)
        assert proc.poll() is None, "no key closes the panel"
        assert not [s for s in _H.seen if s["m"] == "POST"], "drawing the panel and pressing keys must post nothing"
        proc.send_signal(signal.SIGINT)
        assert _wait_reading(proc, master, 15)[0] == 0
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_the_real_panel_ends_on_sigint_and_when_its_server_ends(server):
    import pty

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    for how in ("sigint", "server-gone"):
        master, slave = pty.openpty()
        env = dict(os.environ, TERM="xterm-256color", PYTHONPATH=str(REPO), OO_PANEL_LANG="en")
        pid = sleeper.pid if how == "server-gone" else os.getpid()
        proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(server), "--server-pid", str(pid)],
                                cwd=str(REPO), env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        try:
            _read_until(master, b"Stop app", 20)
            if how == "sigint":
                proc.send_signal(signal.SIGINT)
            else:
                sleeper.kill()
                sleeper.wait()
            assert _wait_reading(proc, master, 15)[0] == 0
        finally:
            with contextlib.suppress(OSError):
                proc.kill()
            os.close(master)


# --------------------------------------------------------------------------- the launcher with the panel


def _tree_with_panel(tmp_path: Path, panel_body: str, server_body: str = "trap 'exit 143' TERM\nwhile :; do sleep 0.1; done\n"):
    from tests.test_exit_evidence import _launcher_tree

    root, env = _launcher_tree(tmp_path, server_body)
    (root / "src" / "tui").mkdir(parents=True)
    (root / "src" / "tui" / "panel.py").write_text("# stand-in\n", encoding="utf-8")
    py = root / ".venv" / "bin" / "python"
    py.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > \"$OO_TEST_PANEL_ARGS\"\n[ -t 0 ] && echo tty >> \"$OO_TEST_PANEL_ARGS\"\n"
                  # presence only, never a value (the passphrase rule): one "held:NAME=set|unset" line per name in
                  # OO_TEST_PRESENCE_NAMES, which the test hands over in the environment so no name is written in this file
                  "for n in $OO_TEST_PRESENCE_NAMES; do if [ -n \"${!n+x}\" ]; then s=set; else s=unset; fi; "
                  "echo \"held:$n=$s\" >> \"$OO_TEST_PANEL_ARGS\"; done\n" + panel_body,
                  encoding="utf-8")
    py.chmod(0o755)
    env.update(OO_TEST_PANEL_ARGS=str(tmp_path / "panel.args"),
               OO_TEST_PRESENCE_NAMES=" ".join((*P.HELD_ENV_VARS, "OO_TEST_PANEL_ARGS")))  # the last is the control: always set
    return root, env


#: the stand-in panel waits for the server pid it was handed, as the real one does
_WAIT_FOR_SERVER = 'while [ "$1" != "--server-pid" ]; do shift; done; s=$2\nwhile kill -0 "$s" 2>/dev/null; do sleep 0.1; done\n'


def _launch(root: Path, env: dict[str, str], *, stdout_tty: bool = True):
    import pty

    master, slave = pty.openpty()
    proc = subprocess.Popen(["bash", str(root / "scripts" / "launch.sh")], cwd=str(root), env=env, stdin=slave,
                            stdout=slave if stdout_tty else subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    os.close(slave)
    return proc, master


def _wait_file(p: Path, secs: float) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end and not p.exists():
        time.sleep(0.05)
    return p.exists()


def _drain(master: int, secs: float = 5.0, *, _select=select.select, _read=os.read) -> None:
    """Read what the terminal holds, and stop at its end or after ``secs``.

    Once every process has closed the slave side, Linux answers a read on the master with EIO, but macOS answers with an
    empty read and select keeps calling the master readable, so a loop that stops only on an error spins forever (row 95:
    macOS observation shard 3 sat in here until the job cap). An empty read is the end, and the deadline bounds a writer
    that never stops.
    """
    end = time.monotonic() + secs
    with contextlib.suppress(OSError):
        while time.monotonic() < end and _select([master], [], [], 0)[0]:
            if not _read(master, 65536):
                return


def test_the_drain_stops_at_an_empty_read_and_at_its_deadline():
    """Row 95: macOS answers an empty read at the end of a terminal and keeps calling it readable; the drain must stop."""
    reads: list[int] = []
    readable = lambda r, w, x, t=None: (r, [], [])  # noqa: E731 - always readable, as macOS answers at the end
    t0 = time.monotonic()
    _drain(99, _select=readable, _read=lambda fd, n: reads.append(fd) or b"")
    assert reads == [99] and time.monotonic() - t0 < 1
    # a writer that never stops: bounded by the deadline, not by the data
    t0 = time.monotonic()
    _drain(99, secs=0.3, _select=readable, _read=lambda fd, n: b"x")
    assert time.monotonic() - t0 < 2


@posix_only
def test_the_launcher_starts_the_panel_with_its_server_pid_on_a_terminal(tmp_path):
    root, env = _tree_with_panel(tmp_path, _WAIT_FOR_SERVER)
    env.update(OO_DB_PASSPHRASE="never-in-the-panel", OO_KEY_PASSPHRASE="never-either")
    proc, master = _launch(root, env)
    try:
        assert _wait_file(tmp_path / "panel.args", 30), "the panel was not started"
        time.sleep(0.3)
        args = (tmp_path / "panel.args").read_text(encoding="utf-8").split("\n")
        server_pid = (tmp_path / "server.pid").read_text(encoding="utf-8").strip()
        assert args[:2] == ["-m", "src.tui.panel"]
        assert args[args.index("--server-pid") + 1] == server_pid
        assert args[args.index("--port") + 1] == "8000"
        assert "tty" in args, "the panel must keep the terminal as its input (<&0), not bash's /dev/null"
        assert "held:OO_TEST_PANEL_ARGS=set" in args, "the control: the stand-in sees the rest of the environment"
        for name in P.HELD_ENV_VARS:
            assert f"held:{name}=unset" in args, f"the panel was handed {name}: launch.sh must start it without them"
        # A TERM to the launcher still stops the server AT ONCE with the panel running (a foreground panel would hold the trap back).
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        rc, _ = _wait_reading(proc, master, 20)
        assert time.monotonic() - t0 < 10
        assert rc == 143
        assert not P.pid_alive(int(server_pid))
    finally:
        _drain(master)
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


@posix_only
def test_a_closed_panel_leaves_the_launcher_holding_the_server_and_its_status(tmp_path):
    root, env = _tree_with_panel(tmp_path, "exit 10\n")
    proc, master = _launch(root, env)
    try:
        assert _wait_file(tmp_path / "panel.args", 30)
        time.sleep(0.5)
        assert proc.poll() is None, "closing the panel must not end the launcher or the app"
        server_pid = int((tmp_path / "server.pid").read_text(encoding="utf-8").strip())
        os.kill(server_pid, signal.SIGTERM)  # a stop from outside, as the in-app power button is
        assert _wait_reading(proc, master, 20)[0] == 143
    finally:
        _drain(master)
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


@posix_only
@pytest.mark.parametrize("case", ["OO_PANEL=0", "stdout-not-a-terminal"])
def test_no_panel_without_a_terminal_or_when_turned_off(tmp_path, case):
    root, env = _tree_with_panel(tmp_path, _WAIT_FOR_SERVER)
    if case == "OO_PANEL=0":
        env["OO_PANEL"] = "0"
    proc, master = _launch(root, env, stdout_tty=case != "stdout-not-a-terminal")
    try:
        assert _wait_file(tmp_path / "server.pid", 30)
        time.sleep(1.5)
        assert not (tmp_path / "panel.args").exists()
        proc.send_signal(signal.SIGTERM)
        assert _wait_reading(proc, master, 20)[0] == 143
    finally:
        _drain(master)
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


def test_launch_cmd_asks_for_the_panel_and_launch_server_runs_it_in_the_same_window():
    """R658: one window. launch.cmd no longer `start`s a second window for the panel; it hands the venv's python to
    launch_server.ps1, which checks curses and starts the panel in the same console with the server's pid."""
    cmd = (REPO / "scripts" / "launch.cmd").read_text(encoding="utf-8")
    assert "-m src.tui.panel" not in cmd and 'start "Open Omniscience panel"' not in cmd
    assert 'if not "%OO_PANEL%"=="0" if exist ".venv\\Scripts\\python.exe" set "PANELPY=.venv\\Scripts\\python.exe"' in cmd
    assert 'if defined PANELPY set PANELARG=-PanelPython "%PANELPY%"' in cmd
    assert '-Marker "%MARK%" %PANELARG% -Port "%PORT%" -Url "%URL%/"' in cmd, "no empty -PanelPython reaches PowerShell 5.1"
    ps1 = (REPO / "scripts" / "launch_server.ps1").read_text(encoding="utf-8")
    start = ps1.index("$panel = [System.Diagnostics.Process]::Start((New-PanelStartInfo $panelArgs))")
    assert ps1.index("[void]$p.Start()") < start, "the panel starts after the server, whose pid it is handed"
    assert ps1.index("if ($cp.ExitCode -eq 0) {") < start, "only when curses imports"
    assert '"-m src.tui.panel --port $Port --server-pid $($p.Id)"' in ps1
    assert "$si.UseShellExecute = $false" in ps1, "the same console: no new window"
    assert ps1.index("$panel.WaitForExit(15000)") > ps1.index("$p.WaitForExit()"), "the console is the launcher's again before it prints"


def test_a_long_log_never_pushes_the_buttons_off_a_short_terminal_and_scrolls():
    log = P.ActivityLog()
    for i in range(500):
        log.add(f"line {i}", at=1_000_000.0 + i)
    st = P.PanelState()
    lines, btns = P.build_screen(_snap(), 120, st, "u", 0.0, log=log, windows=False, height=24)
    assert len(lines) == 24 and max(b.row for b in btns) < 24
    text = "\n".join(t for t, _ in lines)
    assert "line 499" in text and "line 400" not in text, "newest at the bottom, following"
    st.scroll = 100
    lines, _ = P.build_screen(_snap(), 120, st, "u", 0.0, log=log, windows=False, height=24)
    text = "\n".join(t for t, _ in lines)
    assert "line 399" in text and "line 499" not in text and "100 newer lines below" in text
    st.scroll = 10**9
    P.build_screen(_snap(), 120, st, "u", 0.0, log=log, windows=False, height=24)
    assert st.scroll == 500 - (24 - 3 - 1 - 4), "clamped to the oldest line"


def test_the_log_keeps_the_newest_lines_and_counts_the_rest():
    log = P.ActivityLog(keep=10)
    for i in range(25):
        log.add(f"l{i}", at=1_000_000.0)
    assert len(log.lines) == 10 and log.total == 25 and log.dropped == 15
    assert log.lines[-1].text == "l24"
    lines, _ = P.build_screen(_snap(), 120, P.PanelState(), "u", 0.0, log=log, windows=False, height=30)
    assert any("15 older lines not kept" in t for t, _ in lines)


def test_a_new_day_gets_a_dated_rule_in_the_log():
    log = P.ActivityLog()
    log.add("a", at=time.mktime((2026, 11, 10, 23, 59, 0, 0, 0, -1)))
    log.add("b", at=time.mktime((2026, 11, 11, 0, 1, 0, 0, 0, -1)))
    assert [ln.style for ln in log.lines] == ["normal", "date", "normal"]
    assert "2026" in log.lines[1].text


def test_one_click_is_one_event():
    """Press, release and click in the mask turned one click into two events, and the second answered the question the first had asked."""
    assert "mousemask(curses.BUTTON1_PRESSED | wheel_up | wheel_down)" in SRC  # the wheel is two other buttons: no second click event
    assert "bstate & curses.BUTTON1_PRESSED" in SRC


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_a_server_ending_while_the_log_is_shown_ends_the_panel_cleanly(server):
    """Leaving the log view through a stop used to call endwin() twice and print 'could not start' above the launcher's message."""
    import pty

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    master, slave = pty.openpty()
    env = dict(os.environ, TERM="xterm-256color", PYTHONPATH=str(REPO), OO_PANEL_LANG="en")
    proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(server), "--server-pid", str(sleeper.pid)],
                            cwd=str(REPO), env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        _read_until(master, b"Stop app", 20)
        os.write(master, b"l")
        out = _read_until(master, b"Press any key to return", 10)
        assert b"Press any key to return" in out
        sleeper.kill()
        sleeper.wait()
        rc, tail = _wait_reading(proc, master, 15)
        assert rc == 0
        tail += _read_until(master, b"could not start", 1)
        assert b"could not start" not in tail
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


# --------------------------------------------------------------------------- R658: the activity log, the identity watch, the redraw


def test_the_watcher_writes_one_line_per_change_and_nothing_when_nothing_changed():
    w = P.Watcher()
    first = _snap(jobs=[P.Job("wiki-dump", "frwiki", "running", percent=12.0, id="dump:fr"), P.Job("osm", "Belgium", "queued", id="osm:be")])
    w.observe(first, 0.0)
    assert w.observe(first, 3.0) == [], "an unchanged read writes nothing"
    moved = _snap(jobs=[P.Job("wiki-dump", "frwiki", "running", percent=34.0, id="dump:fr"),
                        P.Job("osm", "Belgium", "running", percent=1.0, id="osm:be")])
    lines = [t for t, _ in w.observe(moved, 6.0)]
    assert "Belgium: started  1 %" in lines
    assert any(t.startswith("frwiki: 30 %") for t in lines), "one line per 10 % crossed, at the highest crossed"
    assert not any("20 %" in t for t in lines)
    done = _snap(online=False, collecting=False, jobs=[P.Job("osm", "Belgium", "failed", percent=2.0, id="osm:be")])
    lines = [t for t, _ in w.observe(done, 9.0)]
    assert "frwiki: no longer listed (finished or removed)." in lines
    assert "Belgium: FAILED  2 %" in lines
    assert "Network: offline (airplane mode)." in lines and "Collection stopped." in lines


def test_one_failed_jobs_read_does_not_replay_every_job():
    w = P.Watcher()
    job = P.Job("osm", "Belgium", "running", percent=5.0, id="osm:be")
    assert any(t.startswith("Under way: Belgium") for t, _ in w.observe(_snap(jobs=[job]), 0.0))
    w.observe(_snap(jobs_known=False, jobs=[]), 3.0)
    assert w.observe(_snap(jobs=[job]), 6.0) == [], "the read after a failed one compares with the last one that listed the jobs"


def test_silence_is_written_once_and_the_return_says_how_long():
    w = P.Watcher()
    assert [t for t, _ in w.observe(P.Snapshot(), 0.0)] == [], "before the first answer the header says Starting"
    assert [t for t, _ in w.observe(_snap(), 5.0)][0].startswith("The app answers (version 0.5.0)")
    gone = [t for t, _ in w.observe(P.Snapshot(), 10.0)]
    assert len(gone) == 1 and "stopped answering" in gone[0] and "keeps trying" in gone[0]
    assert w.observe(P.Snapshot(), 13.0) == [] and w.silent_for(200.0) == 190.0
    back = [t for t, _ in w.observe(_snap(), 200.0)]
    assert back == ["The app answers again, after 3m 10s without an answer."]
    lines, _ = P.build_screen(P.Snapshot(), 200, P.PanelState(), "u", 0.0, silent_for=75.0, windows=False)
    assert any("not answering for 1m 15s" in t for t, _ in lines)


def test_the_log_stays_where_the_reader_scrolled_while_lines_arrive():
    s = P.Session(port=1, url="u", server=P.ServerProcess(None))
    answers = {"/api/health": {"version": "1"}, "/api/jobs": {"jobs": []}}
    s.state.scroll = 5
    P.refresh(s, 0.0, fetch=_Fetch(answers))
    assert s.state.scroll == 5 + s.activity.total, "every new line pushes the view back by one, so what was read stays put"
    s.state.scroll = 0
    n = s.activity.total
    P.refresh(s, 3.0, fetch=_Fetch({**answers, "/api/scheduler/status": {"online": False}}))
    assert s.activity.total == n + 1 and s.state.scroll == 0, "following the log: it stays at the newest line"


def test_actions_are_written_in_the_log_too():
    log, st = P.ActivityLog(), P.PanelState()
    P.do_action("pause", st, _snap(), 8000, "u", 0.0, fetch=_Fetch(), log=log)
    P.do_action("open", st, _snap(), 8000, "u", 1.0, fetch=_Fetch(), opener=lambda u: False, log=log)
    texts = [ln.text for ln in log.lines]
    assert texts[0].startswith("Collection paused") and texts[1].startswith("Could not open a browser")


@posix_only
def test_the_server_is_watched_by_identity_so_an_ended_or_unreaped_one_is_gone():
    if not P.ServerProcess(os.getpid()).pinned:
        pytest.skip("no psutil here")
    me = P.ServerProcess(os.getpid())
    assert me.pinned and me.alive()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    watched = P.ServerProcess(child.pid)
    assert watched.alive()
    child.kill()
    deadline = time.monotonic() + 10
    while watched.alive() and time.monotonic() < deadline:  # not reaped yet: a zombie, which os.kill(pid, 0) still calls alive
        time.sleep(0.05)
    assert not watched.alive()
    child.wait()
    assert not watched.alive() and not P.ServerProcess(child.pid).alive()


def test_a_pid_given_to_another_program_is_not_the_server(monkeypatch):
    """The start time is part of the identity: psutil's is_running() says False once the pid holds another process."""
    sp = P.ServerProcess(os.getpid())
    if not sp.pinned:
        pytest.skip("no psutil here")

    class _Reused:
        def is_running(self):
            return False

        def status(self):
            return "running"

    sp._proc = _Reused()
    assert not sp.alive()


def _main_with_wrapper(monkeypatch, wrapper):
    if P.curses is None:
        pytest.skip("no curses here")
    monkeypatch.setattr(P.signal, "signal", lambda *a: None)
    monkeypatch.setattr(P.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(P.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(P.curses, "wrapper", wrapper)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    return P.main(["--port", "8123"])


def test_an_error_inside_the_panel_redraws_it_with_its_log(monkeypatch):
    calls: list = []

    def wrapper(fn, session):
        calls.append(session)
        session.drawn = True
        if len(calls) == 1:
            raise ValueError("a secret-looking message that must never be shown")
        return 0

    assert _main_with_wrapper(monkeypatch, wrapper) == 0
    assert len(calls) == 2 and calls[0] is calls[1], "the same session, so the log survives"
    texts = [ln.text for ln in calls[1].activity.lines]
    assert "The panel hit an error (ValueError) and redrew itself." in texts
    assert not any("secret-looking" in t for t in texts)


def test_repeated_errors_end_the_panel_and_say_so(monkeypatch, capsys):
    def wrapper(fn, session):
        session.drawn = True
        raise KeyError("x")

    assert _main_with_wrapper(monkeypatch, wrapper) == P.PANEL_FAILED
    err = capsys.readouterr().err
    assert "stopped after repeated errors (KeyError)" in err and "http://127.0.0.1:8123/" in err


def test_a_terminal_that_curses_cannot_drive_still_says_so(monkeypatch, capsys):
    def wrapper(fn, session):
        raise P.CursesError("setupterm")

    assert _main_with_wrapper(monkeypatch, wrapper) == 3
    assert "could not start (error)" in capsys.readouterr().err


class _Quiet(_H):
    """Answers the panel at first, then stops answering (a busy or sleeping server): the connection is accepted and never replied to."""

    quiet = False

    def do_GET(self):
        if _Quiet.quiet:
            time.sleep(5)
            return
        super().do_GET()


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_a_quiet_server_keeps_its_panel_and_it_says_so(monkeypatch):
    """R658, the field report: the panel closed when the server went quiet. Here it shows the silence and stays."""
    import pty

    if not P.ServerProcess(os.getpid()).pinned:
        pytest.skip("no psutil here")
    _H.seen, _Quiet.quiet = [], False
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Quiet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    master, slave = pty.openpty()
    env = dict(os.environ, TERM="xterm-256color", PYTHONPATH=str(REPO), OO_PANEL_LANG="en")
    proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(srv.server_address[1]), "--server-pid", str(os.getpid())],
                            cwd=str(REPO), env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        assert b"Collection is running" in _read_until(master, b"Collection is running", 20)
        _Quiet.quiet = True
        out = _read_until(master, b"stopped answering", 30)
        assert b"stopped answering" in out
        out = _read_until(master, b"not answering for", 15)
        assert b"not answering for" in out
        assert proc.poll() is None, "silence is shown, never acted on"
        _Quiet.quiet = False
        assert b"answers again" in _read_until(master, b"answers again", 30)
        proc.send_signal(signal.SIGINT)
        assert _wait_reading(proc, master, 15)[0] == 0
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)
        srv.shutdown()
        srv.server_close()


def test_the_log_view_is_in_cbreak_before_it_asks_for_a_key():
    """The prompt is written only once the terminal reads single keys: a key pressed the moment the prompt shows must answer it
    (written before setcbreak, it landed in line mode or was flushed away, and the view never returned; CI flake 2026-11-13)."""
    body = inspect.getsource(P._show_log)
    assert body.index("tty.setcbreak(fd)") < body.index("Press any key to return"), "cbreak first, then the prompt"


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_the_server_messages_view_returns_on_any_key(server):
    """A click on "Show log" used to leave the panel until Enter, which a click never sends: it read as the panel vanishing."""
    import pty

    master, slave = pty.openpty()
    env = dict(os.environ, TERM="xterm-256color", PYTHONPATH=str(REPO), OO_PANEL_LANG="en")
    proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(server), "--server-pid", str(os.getpid())],
                            cwd=str(REPO), env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        _read_until(master, b"Stop app", 20)
        os.write(master, b"l")
        assert b"Press any key to return" in _read_until(master, b"Press any key to return", 10)
        os.write(master, b"x")
        assert b"Stop app" in _read_until(master, b"Stop app", 10), "back in the panel after one key, no Enter"
        assert proc.poll() is None
        proc.send_signal(signal.SIGINT)
        assert _wait_reading(proc, master, 15)[0] == 0
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_without_psutil_an_unreaped_server_still_reads_as_gone():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    deadline = time.monotonic() + 10
    while P.pid_alive(child.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not P.pid_alive(child.pid), "a zombie answers os.kill(pid, 0); /proc says Z"
    child.wait()


def test_a_second_signal_does_not_cut_the_restore_short_and_ctrl_c_on_windows_is_sent_as_a_break():
    assert "if session.stopping[0]:\n            return" in SRC
    assert "except _Stop:\n                raise" in SRC, "a signal inside psutil is never swallowed"
    assert "IS_WINDOWS and ch == 3" in SRC and "GenerateConsoleCtrlEvent(0, 0)" in SRC


# --------------------------------------------------------------------------- the panel's language (OPEN_QUEUE item 39, R665)

from src.tui import locale as L  # noqa: E402

LOCALES = REPO / "src" / "static" / "locales"
CODES = sorted(p.stem for p in LOCALES.glob("*.json"))


@pytest.fixture(autouse=True)
def _english_after_each_test():
    yield
    P.set_language(L.Translator())


def _panel_keys() -> set[str]:
    """Every string the panel translates: the first argument of each _t()/_tf() call, plus the state words and weekday names it looks up
    through a table (read from the module, so a word added there is checked too)."""
    import ast

    keys = set()
    for n in ast.walk(ast.parse(SRC)):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("_t", "_tf"):
            arg = n.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                keys.add(arg.value)
                continue
            # The only lookups through a variable, each over a closed set this test adds below; anything else must be a literal.
            assert ast.unparse(arg) in ("_STATE_WORDS[state]", "j.state", "_WEEKDAYS[lt.tm_wday]"), (
                f"line {n.lineno}: the panel translates literal strings, so this test can see every key")
    return keys | set(P._STATE_WORDS.values()) | set(P._WEEKDAYS) | {"changed"} | {"running", "queued", "paused"}


def test_every_panel_string_is_a_key_in_all_twelve_locales_with_its_placeholders():
    keys = _panel_keys()
    assert len(keys) > 60, "the AST walk found the panel's strings"
    assert len(CODES) == 12
    for code in CODES:
        table = load_locale(LOCALES / f"{code}.json")
        missing = sorted(k for k in keys if k not in table)
        assert not missing, (code, missing[:5])
        for k in keys:
            assert sorted(re.findall(r"\{(\w+)\}", table[k])) == sorted(re.findall(r"\{(\w+)\}", k)), (code, k, table[k])


def test_the_locale_reader_falls_back_to_english_for_a_missing_key_or_language():
    tr, note = L.load("fr")
    assert tr.code == "fr" and note is None
    assert tr.t("Collection stopped.") == "Collecte arrêtée."
    assert tr.t("a sentence no locale carries") == "a sentence no locale carries"
    assert tr.tf("Collection: {phase}.", phase="x") == "Collecte : x."
    for code in ("xx", "", None, "C", "POSIX", "../en", "en/../../etc"):
        tr, note = L.load(code)
        assert tr.code == "en" and note is None, code
        assert tr.t("Collection stopped.") == "Collection stopped."


def test_tf_never_raises_on_braces_in_a_value_or_a_missing_value():
    tr = L.Translator()
    assert tr.tf("fetching {host}", host="{evil} {0}") == "fetching {evil} {0}"
    assert tr.tf("fetching {host}") == "fetching {host}"
    bad = L.Translator("xx", {"fetching {host}": "{host} {0} {"})
    assert bad.tf("fetching {host}", host="h") == "h {0} {"


def test_arabic_stays_english_and_says_so_once_r665():
    tr, note = L.load("ar")
    assert tr.code == "en" and tr.t("Collection stopped.") == "Collection stopped."
    assert note and "Arabic" in note and "English" in note
    assert not any("؀" <= ch <= "ۿ" for ch in note), "no unshaped Arabic is ever printed"
    session = P.Session(port=1, url="u", server=P.ServerProcess(None))
    P.apply_language(session, "ar", env={})
    P.apply_language(session, "ar", env={})
    assert [ln.text for ln in session.activity.lines] == [note], "said once, not at every read"
    P.apply_language(session, "fr", env={})
    assert session.lang_code == "fr" and P._t("Collection stopped.") == "Collecte arrêtée."


def test_the_language_is_chosen_in_order_override_reported_terminal_english():
    assert L.choose(None, {}).__getitem__(0).code == "en"
    assert L.choose(None, {"LANG": "de_DE.UTF-8"})[0].code == "de"
    assert L.choose(None, {"LANG": "de_DE.UTF-8", "LC_ALL": "ja_JP.UTF-8"})[0].code == "ja"
    assert L.choose(None, {"LANG": "C.UTF-8"})[0].code == "en"
    assert L.choose("fr", {"LANG": "de_DE.UTF-8"})[0].code == "fr", "the browser's choice beats the terminal's locale"
    assert L.choose("fr", {"LANG": "de_DE.UTF-8", "OO_PANEL_LANG": "es"})[0].code == "es"
    assert L.choose("tlh", {"LANG": "de_DE.UTF-8"})[0].code == "de", "a language with no locale file is passed over"
    assert L.choose("pt-BR", {})[0].code == "pt"


def test_widths_are_terminal_cells_so_cjk_buttons_and_lines_fit():
    assert L.cols("abc") == 3 and L.cols("収集") == 4 and L.cols("é") == 1
    assert L.clip("収集中です", 5) == "収集" and L.cols(L.pad("収集", 7)) == 7
    for code in ("ja", "zh", "hi", "bn", "ru"):
        P.set_language(L.load(code)[0])
        snap = _snap()
        for width in (40, 80, 120):
            lines, btns = P.build_screen(snap, width, P.PanelState(), "http://127.0.0.1:8000/", time.time(), windows=False, height=30)
            assert all(L.cols(t) <= width - 1 for t, _ in lines), (code, width)
            for b in btns:
                assert b.width == L.cols(b.label) + 4 and b.col + b.width <= max(width - 1, b.width), (code, width, b)
    P.set_language(L.load("ja")[0])
    lines, _ = P.build_screen(_snap(), 120, P.PanelState(), "u", time.time(), windows=False, height=30)
    assert any("収集中" in t for t, _ in lines), "the status line is in Japanese"


def test_a_change_of_language_is_not_read_as_a_change_of_lock_state():
    w = P.Watcher()
    s1 = _snap()
    s1.lock_state = "unlocked-encrypted"
    first = w.observe(s1, 0.0)
    assert any(t == "Unlocked (encrypted)." for t, _ in first)
    P.set_language(L.load("fr")[0])
    s2 = _snap()
    s2.lock_state = "unlocked-encrypted"
    assert not [t for t, _ in w.observe(s2, 1.0) if "verrouill" in t.lower()], "same state, new language: no new lock line"


def test_the_reported_language_is_read_from_the_app_and_never_unlocks_anything():
    calls = []

    def fetch(port, method, path, body=None, timeout=3.0):
        calls.append((method, path))
        return {"/api/ai/interface-language": {"lang": "de"}}.get(path, {"_error": 404} if path != "/api/health" else {"version": "1"})

    session = P.Session(port=1, url="u", server=P.ServerProcess(None))
    P.refresh(session, 100.0, fetch)
    assert session.lang_code == "de" and session.lang_reported == "de"
    assert ("GET", "/api/ai/interface-language") in calls
    assert all(m == "GET" for m, _ in calls)
    n = len(calls)
    P.refresh(session, 110.0, fetch)
    assert ("GET", "/api/ai/interface-language") not in calls[n:], "read again only after LANG_RECHECK_S"
    assert P.read_reported_language(1, lambda *a, **k: {"_error": 503}) == (False, None), "a locked app answers locked: no answer"
    assert P.read_reported_language(1, lambda *a, **k: None) == (False, None)
    assert P.read_reported_language(1, lambda *a, **k: {"lang": 7}) == (True, None)
    assert P.read_reported_language(1, lambda *a, **k: {"lang": None}) == (True, None)


def test_a_failed_language_read_keeps_the_language_and_says_nothing_again():
    """One timed-out or locked read must not flip a French panel to English for a minute, nor repeat the Arabic notice (Opus read)."""
    answers = iter([{"lang": "ar"}, {"_error": 503}, None, {"lang": "ar"}, {"lang": "fr"}, {"_error": 503}])

    def fetch(port, method, path, body=None, timeout=3.0):
        if path == "/api/ai/interface-language":
            return next(answers)
        return {"version": "1"} if path == "/api/health" else {"_error": 404}

    session = P.Session(port=1, url="u", server=P.ServerProcess(None))
    for i in range(4):
        P.refresh(session, 100.0 + i * (P.LANG_RECHECK_S + 1), fetch)
    notes = [ln.text for ln in session.activity.lines if "right-to-left" in ln.text]
    assert len(notes) == 1, notes
    P.refresh(session, 100.0 + 4 * (P.LANG_RECHECK_S + 1), fetch)
    assert session.lang_code == "fr"
    P.refresh(session, 100.0 + 5 * (P.LANG_RECHECK_S + 1), fetch)
    assert session.lang_code == "fr", "a locked read keeps French"


def test_the_interface_language_route_is_a_read_only_get():
    src = (REPO / "src" / "api" / "ai.py").read_text(encoding="utf-8")
    at = src.index('@router.get("/interface-language")')
    body = src[at: src.index("\n\n\n", at)]
    assert "interface_lang()" in body and "record_interface_lang" not in body and "kv_set" not in body


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_the_real_panel_speaks_the_language_the_browser_reported(server):
    import pty

    _H.lang = "fr"
    master, slave = pty.openpty()
    env = {k: v for k, v in os.environ.items() if k not in ("OO_PANEL_LANG", "LC_ALL", "LC_MESSAGES")}
    env.update(TERM="xterm-256color", PYTHONPATH=str(REPO), LANG="C.UTF-8")
    proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(server), "--server-pid", str(os.getpid())],
                            cwd=str(REPO), env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    os.close(slave)
    try:
        out = _read_until(master, b"La collecte tourne", 20)
        assert b"La collecte tourne" in out, out[-2000:]
        proc.send_signal(signal.SIGINT)
        assert _wait_reading(proc, master, 15)[0] == 0
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


def test_the_panel_says_encrypted_only_on_the_server_s_evidence():
    """R821 (5): the gate's word says a key is held, never that it opened the file."""
    looks = _snap(at_rest_claim="looks_encrypted")
    assert P._lock_text(looks) == ("Unlocked (looks encrypted; not yet checked with your key).", "ok")
    assert "looks encrypted" in P._status_line(looks) and P._lock_key(looks) == "looks"
    assert P._lock_key(_snap(at_rest_claim="")) == "looks", "no claim from the server is never read as encrypted"
    assert P._lock_key(_snap(lock_state="some-new-word")) == "" and P._lock_text(_snap(lock_state="some-new-word")) is None
    assert P._lock_text(_snap()) == ("Unlocked (encrypted).", "ok")


# --------------------------------------------------------------------------- 0.7.2 (R1254): no flicker, the task manager's rows, always there


class _Screen:
    """Records what a frame asks of the terminal."""

    def __init__(self, h=24, w=80):
        self.size, self.calls = (h, w), []

    def getmaxyx(self):
        return self.size

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append(name)


@posix_only
def test_a_full_repaint_writes_every_row_again_and_never_erases_the_window():
    """The user's words: «then a visual reset of the UI». ``clear()`` erases the window before it is written; only a first frame may."""
    frames = {}
    for name, full, clear in (("first", True, True), ("full", True, False), ("plain", False, False)):
        scr = _Screen()
        P._draw(scr, [("x", "normal")], [], {}, full, clear)
        frames[name] = scr.calls
    assert "clear" in frames["first"]
    assert "clear" not in frames["full"] and "clearok" not in frames["full"] and "redrawwin" in frames["full"]
    assert "clear" not in frames["plain"] and "redrawwin" not in frames["plain"]


@posix_only
def test_the_real_panel_never_erases_after_its_first_frame_and_tells_the_server_it_draws(server):
    import pty

    master, slave = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(server), "--server-pid", str(os.getpid())], cwd=str(REPO),
                            env={**os.environ, "TERM": "xterm-256color", "OO_PANEL_LANG": "en", "LANG": "C.UTF-8"}, stdin=slave, stdout=slave,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        first = _read_until(master, b"Stop app", 20)
        assert b"Stop app" in first
        _read_until(master, b"\0never", 1.0)
        os.write(slave, b"a line of something else\r\n")
        after = _read_until(master, b"\0never", P.REPAINT_S * 2 + 1)
        assert b"a line of something else" in after and b"Stop app" in after, "a stray line is covered by the next full repaint"
        assert b"\x1b[2J" not in after and b"\x1b[H\x1b[J" not in after, "erased the window: a flicker"
        words = [r["h"].get("X-OO-Panel") for r in _H.seen if r["p"] == "/api/health"]
        assert words and set(words) == {"drawing"}
        assert not [r for r in _H.seen if r["p"] != "/api/health" and "X-OO-Panel" in r["h"]]
    finally:
        proc.send_signal(signal.SIGINT)
        _wait_reading(proc, master, 20)
        os.close(slave)
        os.close(master)


def test_a_panel_that_only_watches_says_nothing_about_a_window_that_is_not_the_servers(server, monkeypatch):
    monkeypatch.setattr(P, "_WINDOW", [None])
    assert P.api(server, "GET", "/api/health")["status"] == "healthy"
    P._tell_window(P.Session(port=server, url="u", server=P.ServerProcess(None)), "messages")
    assert [r["h"].get("X-OO-Panel") for r in _H.seen] == [None]


def _jobs_answer(*jobs):
    return {"/api/health": {"version": "0.7.2"}, "/api/system/lock-state": {"state": "unlocked-encrypted"}, "/api/jobs": {"jobs": list(jobs)}}


def test_an_import_shows_its_step_and_the_steps_own_counters():
    run = {"kind": "import", "id": "import-queue", "label": "Import", "state": "running", "progress": {"done": 1, "total": 3, "unit": "steps"}}
    f = _Fetch(_jobs_answer(run) | {"/api/backup/import-queue/status": {"state": "running", "elapsed_s": 65, "live": {"progress": {
        "phase_index": 2, "phase_total": 5, "reindex_done": 999, "reindex_total": 1000}}}})
    job = P.take_snapshot(1, f).jobs[0]
    assert job.detail == "phase 2 of 5 · 999 of 1,000 articles · 99 %"
    # nothing about an import is asked while none runs
    f = _Fetch(_jobs_answer(run | {"state": "queued"}))
    P.take_snapshot(1, f)
    assert "/api/backup/import-queue/status" not in [p for _, p, _ in f.calls]


def test_a_percentage_never_reads_a_hundred_while_work_is_left():
    assert P.whole_pct(999, 1000, None) == 99
    assert P.whole_pct(None, None, 99.9) == 99
    assert P.whole_pct(1000, 1000, 99.0) == 100
    assert P.whole_pct(None, None, None) is None


def test_a_job_row_leaves_out_what_was_not_measured():
    assert "/s" not in " ".join(P.job_figures(P.Job("osm-map", "x", "running", done=1024, total=4096, unit="bytes")))
    measured = " ".join(P.job_figures(P.Job("osm-map", "x", "running", done=1024, total=4096, unit="bytes", rate=2048.0, eta_s=61)))
    assert "/s" in measured and "left" in measured
    assert "no data for" in " ".join(P.job_figures(P.Job("osm-map", "x", "running", idle_s=30)))
    queued = P.job_figures(P.Job("wiki-dump", "x", "queued", percent=0.0, queue_position=2))
    assert queued == ["queued #2"], "a waiting download has no bar"


def test_a_failed_and_a_paused_job_say_why():
    f = _Fetch(_jobs_answer({"kind": "wiki-dump", "id": "dump:fr", "label": "fr", "state": "paused", "paused_by": "airplane"},
                            {"kind": "osm-map", "id": "osm:be", "label": "be", "state": "failed", "error": "HTTP 503\n\x1b[2Jx",
                             "retry_in_s": 61, "attempts": 2, "max_attempts": 5}))
    paused, failed = P.take_snapshot(1, f).jobs
    assert paused.why == "Paused by airplane mode. Resume asks to go online first."
    assert failed.why.startswith("Failed: HTTP 503") and "Retrying in 2 min (attempt 2 of 5)" in failed.why
    assert "\x1b" not in failed.why and "\n" not in failed.why, "an error text must not move the cursor"


def test_a_download_of_unknown_size_shows_what_it_received_and_no_percentage():
    """The server sends ``percent: 0.0`` where it has no total: nothing measured that zero."""
    f = _Fetch(_jobs_answer({"kind": "wiki-dump", "id": "dump:fr", "label": "fr", "state": "running",
                             "progress": {"done": 123_000_000, "total": None, "unit": "bytes", "percent": 0.0}}))
    fig = " ".join(P.job_figures(P.take_snapshot(1, f).jobs[0]))
    assert "%" not in fig and fig.startswith("1") and "MB" in fig


def test_a_figure_is_shown_whole_or_not_at_all():
    """``1,206 / 13,400`` cut at the window's edge reads ``1,206 / 1``."""
    jobs = [P.Job("collect", "Collection", "running", done=1206, total=13400, unit="sources"),
            P.Job("wiki-dump", "English Wikipedia, all articles", "running", done=2.4e9, total=22.6e9, unit="bytes", rate=12.3e6, eta_s=1700)]
    for width in range(30, 140):
        for (text, _), job in zip(P.job_rows(jobs, width, 10), jobs, strict=True):
            assert P.L.cols(text) <= width - 1, (width, text)
            shown = [b for bar in (P.BAR_COLS, P.BAR_COLS // 2, 0) for n in range(1, 9) for b in ["  ".join(P.job_figures(job, bar)[:n])]]
            assert any(text.endswith("  " + b) for b in shown), (width, text)
    assert "/s" in P.job_rows(jobs, 80, 10)[1][0], "the speed is there at the usual width"


def test_a_download_held_by_a_change_of_transport_says_it_waits_for_a_click():
    f = _Fetch(_jobs_answer({"kind": "osm-update", "id": "u", "label": "be", "state": "queued", "queue_position": 1, "held_by": "proxy"}))
    snap = P.take_snapshot(1, f)
    assert snap.jobs[0].why.startswith("Held because the proxy was changed")
    rows = P.job_rows(snap.jobs, 80, 8)
    assert " ".join(t.strip() for t, _ in rows[1:]).endswith("through the proxy now set."), "the whole sentence, over as many lines as it takes"
    js = (REPO / "src" / "static" / "taskmanager.js").read_text(encoding="utf-8")
    assert all(line in js for line in (*P._HELD_BY.values(), P._HELD_OTHERWISE)), "the task manager's own sentences"


def test_why_a_job_stands_still_comes_before_what_a_running_one_says():
    jobs = [P.Job("collect", "Collection", "running", detail="example.org"), P.Job("import", "Import", "running", detail="phase 2 of 5"),
            P.Job("osm-map", "Bavaria", "paused", why="Paused by you.")]
    rows = [t.strip() for t, _ in P.job_rows(jobs, 80, 4)]
    assert "Paused by you." in rows and "example.org" not in rows
    rows = [t.strip() for t, _ in P.job_rows(jobs, 80, 5)]
    assert "phase 2 of 5" in rows and "example.org" not in rows, "an import's step before the site the header already names"
    long = [P.Job("osm-map", "Bavaria", "queued", why=P._HELD_BY["proxy"])]
    assert P.job_rows(long, 60, 2)[1][0].endswith("…"), "a sentence that is cut says so"


def test_an_import_that_left_a_backup_out_says_so():
    f = _Fetch(_jobs_answer({"kind": "import", "id": "import-queue", "label": "Import", "state": "running", "items_left_out": 2}))
    assert P.take_snapshot(1, f).jobs[0].why == "Left out: 2"


def test_numbers_are_grouped_as_hindi_and_bengali_write_them(monkeypatch):
    monkeypatch.setattr(P._TR, "code", "hi")
    assert [P.fmt_num(n) for n in (999, 12345, 1234567, 123456789)] == ["999", "12,345", "12,34,567", "12,34,56,789"]


def test_the_job_rows_count_what_does_not_fit_and_leave_the_log_its_rows():
    jobs = [P.Job("task", f"job {i}", "running", id=str(i)) for i in range(40)]
    rows = P.job_rows(jobs, 80, 6)
    assert len(rows) == 6 and "and 35 more" in rows[-1][0]
    lines, _ = P.build_screen(_snap(jobs=jobs), 80, P.PanelState(), "u", 0.0, height=24, windows=False)
    text = [t for t, _ in lines]
    rule = next(i for i, t in enumerate(text) if " Activity " in t)
    bottom = next(i for i, t in enumerate(text) if "close the browser" in t)
    assert len(text) <= 24 and bottom - 1 - (rule + 1) >= P.LOG_MIN_ROWS
    assert P.job_rows(jobs, 80, 0) == []


def test_a_read_the_busy_app_did_not_answer_keeps_the_last_rows_and_says_when_they_were_read():
    answers = _jobs_answer({"kind": "import", "id": "i", "label": "Import", "state": "running"})
    session = P.Session(port=1, url="u", server=P.ServerProcess(None))
    P.refresh(session, 1.0, _Fetch(answers))
    P.refresh(session, 2.0, _Fetch(answers | {"/api/jobs": None}))
    assert [j.label for j in session.snap.jobs] == ["Import"] and session.snap.jobs_at
    lines, _ = P.build_screen(session.snap, 100, P.PanelState(), "u", 0.0, windows=False)
    assert any("(server busy)" in t for t, _ in lines)
    # a locked app has no jobs to show, and shows none
    P.refresh(session, 3.0, _Fetch(answers | {"/api/jobs": None, "/api/system/lock-state": {"locked": True, "state": "locked"}}))
    assert session.snap.jobs == []


def test_the_collected_bytes_become_a_rate_only_between_two_reads_of_one_run():
    session = P.Session(port=1, url="u", server=P.ServerProcess(None))

    def read(total, at):
        P.refresh(session, at, _Fetch(_jobs_answer({"kind": "collect", "id": "c", "state": "running"}) | {"/api/system/vitals": {"at": at, "scraping": {"bytes_total": total}}}))
        return session.snap.jobs[0].rate

    assert read(1000, 10.0) is None
    assert read(5000, 14.0) == 1000
    assert read(200, 18.0) is None, "the app started again and counts from zero"


def _piped_launch(root: Path, env: dict[str, str]):
    """The launcher as ``curl ... | bash`` leaves it: its input is a pipe, its output and its controlling terminal are the window."""
    import pty

    pid, master = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        os.chdir(root)
        r, w = os.pipe()
        os.close(w)
        os.dup2(r, 0)
        os.execve("/bin/bash", ["bash", str(root / "scripts" / "launch.sh")], env)
    return pid, master


def _end_of(pid: int, master: int, secs: float) -> int | None:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        _drain(master, 0.2)
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.05)
    return None


@posix_only
def test_the_panel_is_shown_when_the_installer_came_through_a_pipe(tmp_path):
    """The user's report: the panel was missing after the install and update by ``curl ... | bash``, whose input is the pipe."""
    root, env = _tree_with_panel(tmp_path, _WAIT_FOR_SERVER)
    pid, master = _piped_launch(root, env)
    try:
        assert _wait_file(tmp_path / "panel.args", 30), "no panel"
        time.sleep(0.3)
        assert "tty" in (tmp_path / "panel.args").read_text(encoding="utf-8").split("\n"), "the panel's keyboard is the terminal"
        os.kill(pid, signal.SIGTERM)
        assert _end_of(pid, master, 20) == 143
    finally:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        os.close(master)


#: A panel that ends when the server it was handed ends, and writes each start's arguments on one line.
_ARGS_PER_START = 'echo "$*" >> "$OO_TEST_PANEL_ARGS.all"\n' + _WAIT_FOR_SERVER


@posix_only
@pytest.mark.parametrize("how", ["close", "ctrl-c", "fast-helper", "crash"])
def test_the_window_an_in_app_update_started_in_shows_the_new_server_and_closing_it_stops_the_app(tmp_path, how):
    """After "Update now" the helper starts the launcher again with no terminal, so the app came back with no window at all. The window
    it was started in waits instead, and stays what it was: closing it, or Ctrl-C in it, stops the app. ``fast-helper``: the new launcher
    has started its server before this window has noticed that the old one ended (an update refused at once), so nothing it wrote may be
    removed here. ``crash``: how the new server ended is said, as for the first one."""
    root, env = _tree_with_panel(tmp_path, _ARGS_PER_START + ("sleep 1.5\n" if how == "fast-helper" else ""))
    # `curl` stands in for the app's health: it answers while the file is there (launch.sh asks nothing else of it).
    up = tmp_path / "up"
    fake = tmp_path / "bin" / "curl"
    fake.write_text(f'#!/usr/bin/env bash\n[ -e "{up}" ]\n', encoding="utf-8")
    fake.chmod(0o755)
    server_sh = tmp_path / "bin" / "open-omniscience"
    server_sh.write_text(server_sh.read_text(encoding="utf-8").replace("\n", f'\ntouch "{up}"\n', 1), encoding="utf-8")
    data = Path(env["OO_DATA_DIR"]) if env.get("OO_DATA_DIR") else root / "data"
    data.mkdir(parents=True, exist_ok=True)
    allargs = tmp_path / "panel.args.all"
    pid, master = _piped_launch(root, env)
    second = helper = None
    try:
        assert _wait_file(allargs, 30)
        first = int((tmp_path / "server.pid").read_text(encoding="utf-8"))
        helper = subprocess.Popen(["sleep", "60"])
        (data / "update.lock").write_text(f"{first} {helper.pid}\n", encoding="utf-8")
        up.unlink()
        os.kill(first, signal.SIGTERM)
        end = time.monotonic() + 20
        seen = b"is being updated" if how == "fast-helper" else b""
        while time.monotonic() < end and b"is being updated" not in seen:
            seen += _read_until(master, b"is being updated", 1.0)
        assert b"is being updated" in seen
        (tmp_path / "server.pid").unlink()
        second = subprocess.Popen(["bash", str(root / "scripts" / "launch.sh")], cwd=str(root), env=env | {"OO_UPDATE_WINDOW": str(first)},
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        _wait_file(tmp_path / "server.pid", 20)
        helper.kill()  # the helper ends once the app answers
        helper.wait()
        while time.monotonic() < end + 20 and len(allargs.read_text(encoding="utf-8").splitlines()) < 2:
            _drain(master, 0.1)
            time.sleep(0.1)
        new = int((tmp_path / "server.pid").read_text(encoding="utf-8"))
        again = allargs.read_text(encoding="utf-8").splitlines()[1]
        assert new != first and f"--server-pid {new}" in again and "--no-messages" in again
        assert not (data / "update-server.pid").exists(), "read once: it must not be believed after the numbers were used again"
        if how == "close":
            os.close(master)
            master = -1
        elif how == "crash":
            os.kill(new, signal.SIGKILL)
            said = _read_until(master, b"Press Enter", 15)
            assert b"stopped unexpectedly (exit status 137)" in said and b"Press Enter" in said, said
            os.write(master, b"\n")
            assert _end_of(pid, master, 10) == 137
        else:
            os.write(master, b"\x03")
        assert second.wait(20) is not None
        assert not P.pid_alive(new), "the app kept running with no window"
    finally:
        for p in (helper, second):
            if p is not None and p.poll() is None:
                p.kill()
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        if master >= 0:
            os.close(master)


@posix_only
def test_a_process_number_left_by_an_older_update_is_not_taken_for_the_app(tmp_path):
    """update-server.pid outlives a restart of the computer, and process numbers are used again: the window would wait for, and then stop,
    a program that is not the app."""
    text = (REPO / "scripts" / "launch.sh").read_text(encoding="utf-8")
    body = text[text.index("oo_update_works() {"):text.index("# Whether an update of server $1 is under way")]
    app = tmp_path / ("a-long-folder-name-" * 8) / "bin" / "open-omniscience"
    app.parent.mkdir(parents=True)
    app.write_text("#!/usr/bin/env bash\nsleep 30 & trap 'kill $!' EXIT; wait\n", encoding="utf-8")
    named = tmp_path / "open-omniscience"
    named.symlink_to("/bin/sleep")
    other, server = subprocess.Popen([str(named), "30"]), subprocess.Popen(["bash", str(app)])  # a program in a folder of that name is not the app
    try:
        said = {}
        for pid in ("0", "1", "00", "-5", "", str(other.pid), str(server.pid)):
            (tmp_path / "update-server.pid").write_text(f"77 {pid}\n", encoding="utf-8")
            (tmp_path / "update.lock").write_text(f"77 {pid}\n", encoding="utf-8")
            r = subprocess.run(["bash", "-c", f'set -euo pipefail; _dd="{tmp_path}"\n{body}\noo_update_server 77; oo_update_works 77 && echo " works" || true'],
                               capture_output=True, text=True, timeout=20, env=os.environ | {"COLUMNS": "80"})
            said[pid] = r.stdout.strip()
        assert said.pop(str(server.pid)) == f"{server.pid} works"
        assert said.pop(str(other.pid)) == "works", "the update's helper is any living program"
        assert set(said.values()) == {""}, said
    finally:
        for p in (other, server):
            p.terminate()
            p.wait()


@posix_only
def test_a_window_that_had_no_part_in_an_update_does_not_take_its_server(tmp_path):
    """A start from the icon while the updated server is still starting: its own server ends ("already running"), and its window ends with it.
    Taking the new server too would make two windows, each of which stops the app when it is closed (R658: one window)."""
    root, env = _tree_with_panel(tmp_path, _ARGS_PER_START)
    data = root / "data"
    data.mkdir(exist_ok=True)
    (data / "update.lock").write_text(f"4141 {os.getpid()}\n", encoding="utf-8")
    left = data / "update-server.pid"
    left.write_text(f"4141 {os.getpid()}\n", encoding="utf-8")  # a living server, brought by the update of another one
    proc, master = _launch(root, env)
    try:
        assert _wait_file(tmp_path / "panel.args.all", 30)
        os.kill(int((tmp_path / "server.pid").read_text(encoding="utf-8")), signal.SIGTERM)
        _wait_reading(proc, master, 20)
        assert len((tmp_path / "panel.args.all").read_text(encoding="utf-8").splitlines()) == 1
        assert left.read_text(encoding="utf-8").startswith("4141 "), "what the update's own window waits for is still there"
    finally:
        _drain(master)
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


@posix_only
def test_a_window_opened_while_the_app_runs_without_one_shows_a_panel_that_only_watches(tmp_path):
    root, env = _tree_with_panel(tmp_path, "exit 0\n")
    fake = tmp_path / "bin" / "curl"
    fake.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    env["OO_PORT"] = "18467"  # no other test's panel is on it
    proc, master = _launch(root, env)
    try:
        assert _wait_reading(proc, master, 20)[0] == 0
        args = (tmp_path / "panel.args").read_text(encoding="utf-8").split("\n")
        assert "--server-pid" not in args and args[args.index("--port") + 1] == "18467"
        assert not (tmp_path / "server.pid").exists(), "never a second server"
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(master)


# --- the controls on one chosen job (R1255) ---------------------------------------------------------------------------------------------


def _control_state(job_id, **kw):
    return P.PanelState(chosen=job_id, **kw)


def _controls(row, *others):
    jobs = P.read_jobs({"jobs": [row, *others]})
    return P.job_controls(jobs[0], jobs)


def _act(control, row, *others, answers=None, opened=None, state=None, now=100.0, yes=False, fresh=None):
    """Press one control on ``row`` (and answer its question with a yes, with ``yes``). Returns the state and what was sent."""
    listed = {"jobs": [row, *others]}
    f = _Fetch({"/api/jobs": listed if fresh is None else fresh, **(answers or {})})
    snap = P.Snapshot(reachable=True, jobs_known=True, jobs=P.read_jobs(listed))
    st = state or _control_state(row["id"])
    for n, action in enumerate([control, "confirm"] if yes else [control]):
        P.do_action(action, st, snap, 8000, "http://127.0.0.1:8000/", now + n, fetch=f,
                    opener=lambda u: (opened if opened is not None else []).append(u) or True)
    return st, [c for c in f.calls if c[0] != "GET"]


_DUMP = {"id": "dump:enwiki:pages", "kind": "wiki-dump", "label": "English"}
_OSM = {"id": "osm:be", "kind": "osm-map", "label": "Belgium"}
_ONLINE = {"/api/scheduler/status": {"online": True}}


def test_a_job_offers_exactly_what_its_task_manager_row_offers():
    assert _controls({**_DUMP, "state": "running"}) == ["halt-pause"]
    assert _controls({**_DUMP, "state": "paused"}) == ["resume"]
    assert _controls({**_DUMP, "state": "failed"}) == ["resume"]
    assert _controls({**_DUMP, "state": "failed", "retry_in_s": 0}) == ["halt-pause", "resume"], "Pause ends the automatic retry"
    first, second = {**_OSM, "state": "queued", "queue_position": 1}, {**_OSM, "id": "osm:fr", "state": "queued", "queue_position": 2}
    assert _controls(first, second) == ["later", "cancel"]
    assert _controls(second, first) == ["earlier", "cancel"]
    assert _controls(first, {**_DUMP, "state": "queued", "queue_position": 2}) == ["cancel"], "each kind has its own queue"
    assert _controls({"id": "task:7", "kind": "x", "label": "Summaries", "state": "running", "actions": ["stop"]}) == ["halt"]
    assert _controls({"id": "task:7", "kind": "x", "label": "Summaries", "state": "running", "actions": []}) == []
    local = {"id": "keyword-fold", "kind": "keyword-fold", "label": "Fold"}
    assert _controls({**local, "state": "running", "actions": ["pause", "cancel"]}) == ["halt-pause"]
    assert _controls({**local, "state": "paused", "actions": ["resume", "cancel"]}) == ["resume", "cancel"]
    assert _controls({**local, "id": "reindex", "kind": "reindex", "state": "paused", "actions": ["resume", "cancel"]}) == ["resume"]
    assert _controls({"id": "llm-bulk-queue", "kind": "llm-bulk-queue", "label": "AI", "state": "paused", "actions": ["resume", "cancel"]}) == ["resume", "cancel"]
    for kind, actions in (("collect", ["stop"]), ("import", ["cancel"]), ("model-pull", ["cancel"]), ("folder-backup", ["resume"]), ("wiki-walk", [])):
        assert _controls({"id": kind, "kind": kind, "label": kind, "state": "running", "actions": actions}) == [], kind


def test_the_download_and_local_kinds_are_the_task_managers():
    js = (REPO / "src" / "static" / "taskmanager.js").read_text(encoding="utf-8")
    for name, kinds in (("isDl", P._DOWNLOADS), ("isLocal", P._LOCAL_JOBS)):
        body = re.search(rf"var {name} = function \(k\) \{{(.*?)\}};", js).group(1)
        assert set(re.findall(r'"([\w-]+)"', body)) == set(kinds), name
    row = next(line for line in js.splitlines() if 'if (j.kind === "llm-bulk-queue" ||' in line)
    assert all(f'j.kind === "{k}"' in row for k in P._LISTED_JOBS) and row.count("j.kind ===") == len(P._LISTED_JOBS)


def test_pause_is_one_press_and_cancel_and_stop_name_the_job_and_need_a_yes():
    _, sent = _act("halt-pause", {**_DUMP, "state": "running"})
    assert sent == [("POST", "/api/jobs/dump:enwiki:pages/cancel", {"only": "pause"})]
    for control, row, word in (("cancel", {**_OSM, "state": "queued", "queue_position": 1}, "Cancel Belgium?"),
                               ("halt", {"id": "task:7", "kind": "x", "label": "Summaries", "state": "running", "actions": ["stop"]}, "Stop Summaries?")):
        st, sent = _act(control, row)
        assert sent == [] and st.ask == control
        snap = P.Snapshot(reachable=True, jobs_known=True, jobs=P.read_jobs({"jobs": [row]}))
        lines, _ = P.build_screen(snap, 120, st, "u", 101.0)
        assert any(t.startswith(word) for t, _s in lines), lines
        _, sent = _act(control, row, state=st, now=102.0)
        assert sent == [], "the same control again only asks again"
        _, sent = _act(control, row, yes=True)
        assert sent == [("POST", f"/api/jobs/{row['id']}/cancel", {})]
        _, sent = _act("confirm", row, state=_control_state(row["id"], ask=control, ask_job=("osm:fr", "France"), ask_until=200.0))
        assert sent == [], "a yes about another job is not a yes about this one"


def test_a_yes_goes_to_the_job_that_was_named_wherever_it_is_in_the_list():
    """Cancel and Stop are bound to the job in the question by its id and its name, never by its place in the list."""
    fr, be = ({**_OSM, "id": f"osm:{c}", "label": n, "state": "queued", "queue_position": 1} for c, n in (("fr", "France"), ("be", "Belgium")))
    _, sent = _act("cancel", fr, be, yes=True, fresh={"jobs": [be, {**fr, "queue_position": 2}]})
    assert sent == [("POST", "/api/jobs/osm:fr/cancel", {})], "it moved"
    for fresh in ([be], [{**fr, "label": "Germany"}, be], [{**be, "id": "osm:de", "label": "France"}]):
        st, sent = _act("cancel", fr, be, yes=True, fresh={"jobs": fresh})
        assert sent == [] and "changed in the meantime" in st.notice, fresh


def test_another_control_or_another_job_withdraws_the_question():
    row = {**_OSM, "state": "queued", "queue_position": 1}
    snap = P.Snapshot(reachable=True, jobs_known=True, jobs=P.read_jobs({"jobs": [row]}))
    for undo in (lambda st: P.do_action("speed", st, snap, 1, "u", 101.0, fetch=_Fetch()), lambda st: P.choose(snap, st, 1), P.withdraw):
        st, _ = _act("cancel", row)
        undo(st)
        assert st.ask_until <= 101.0


def test_a_control_acts_on_what_the_job_is_now():
    row = {**_OSM, "state": "queued", "queue_position": 1}
    for fresh in ({"jobs": []}, {"jobs": [{**row, "state": "running"}]}, {"_error": 500}, {"jobs": None}):
        st, sent = _act("cancel", row, yes=True, fresh=fresh)
        assert sent == [] and st.notice, fresh


def test_a_waiting_download_moves_one_place_in_its_own_queue():
    rows = [{**_OSM, "id": f"osm:{c}", "state": "queued", "queue_position": n} for n, c in ((3, "fr"), (1, "be"), (2, "de"))]
    _, sent = _act("earlier", rows[0], *rows[1:])
    assert sent == [("POST", "/api/jobs/osm/reorder", {"keys": ["be", "fr", "de"]})]
    _, sent = _act("later", {**_DUMP, "state": "queued", "queue_position": 1}, {**_DUMP, "id": "dump:frwiki:pages", "state": "queued", "queue_position": 2})
    assert sent == [("POST", "/api/jobs/dumps/reorder", {"keys": ["frwiki:pages", "enwiki:pages"]})]


def test_a_download_is_resumed_only_online_on_the_approved_transport():
    row = {**_DUMP, "state": "paused", "resume_as_approved": True}
    opened: list[str] = []
    route = "/api/jobs/dump:enwiki:pages/resume"
    for became, said in (({"status": "downloading", "held_by": None}, "Resumed."), ({"status": "queued", "held_by": None}, "Resumed."),
                         ({"status": "queued", "held_by": "proxy"}, "did not go through"), ({"status": "paused", "held_by": None}, "did not go through")):
        st, sent = _act("resume", row, answers={**_ONLINE, route: became}, opened=opened)
        assert sent == [("POST", route, {})] and opened == []
        assert said in st.notice, "a change between the read and the click leaves it held or paused, and the panel does not say otherwise"
    for answer, page in (({"online": False}, "?resume=dump%3Aenwiki%3Apages"), ({"online": None}, "tasks"), ({"online": 0}, "tasks"),
                         ({"online": 1}, "tasks"), ({}, "tasks"), ({"_error": 503}, "tasks"), (None, "tasks")):
        opened = []
        st, sent = _act("resume", row, answers={"/api/scheduler/status": answer}, opened=opened)
        assert sent == [] and opened == [f"http://127.0.0.1:8000/{page}"], (answer, "/?resume= asks only while the app is offline")
        assert "nothing was sent" in st.notice
    for word in (False, None, "yes", 1):
        opened = []
        st, sent = _act("resume", {**row, "resume_as_approved": word}, answers=_ONLINE, opened=opened)
        assert sent == [] and opened == ["http://127.0.0.1:8000/tasks"], word
    for held in ({**_DUMP, "state": "queued", "queue_position": 1, "held_by": "proxy", "resume_as_approved": True},
                 {"id": "osm-update:BEL", "kind": "osm-update", "label": "Belgium", "state": "queued", "held_by": "proxy"}):
        for net in ({"online": True}, {"online": False}):
            opened = []
            _, sent = _act("resume", held, answers={"/api/scheduler/status": net}, opened=opened)
            assert sent == [] and opened == ["http://127.0.0.1:8000/tasks"], held


def test_the_ai_queue_is_resumed_only_while_the_local_engine_answers():
    row = {"id": "llm-bulk-queue", "kind": "llm-bulk-queue", "label": "AI", "state": "paused", "actions": ["resume", "cancel"]}
    _, sent = _act("resume", row, answers={"/api/llm/health": {"available": True}})
    assert sent == [("POST", "/api/jobs/llm-bulk-queue/resume", {})]
    for answer in ({"available": False}, {"available": "yes"}, {}, {"_error": 500}, None):
        opened: list[str] = []
        _, sent = _act("resume", row, answers={"/api/llm/health": answer}, opened=opened)
        assert sent == [] and opened == [], answer


def test_the_speed_button_turns_the_setting_it_just_read():
    for was, wanted in (("maximum", "target"), ("target", "maximum")):
        f = _Fetch({"/api/scheduler/config": {"collect_rate_mode": was}})
        st = P.PanelState()
        P.do_action("speed", st, P.Snapshot(reachable=True), 8000, "u", 100.0, fetch=f)
        assert [c for c in f.calls if c[0] != "GET"] == [("PUT", "/api/scheduler/config", {"collect_rate_mode": wanted})]
        assert st.notice == P._t("That did not go through. Do it in the UI."), "the answer still shows the old speed, so nothing is claimed"
    f = _Fetch({"/api/scheduler/config": None})
    P.do_action("speed", P.PanelState(), P.Snapshot(reachable=True), 8000, "u", 100.0, fetch=f)
    assert all(c[0] == "GET" for c in f.calls)


def test_the_chosen_job_is_marked_shown_and_its_controls_come_first():
    rows = [{**_OSM, "id": f"osm:{n}", "label": f"Region {n}", "state": "queued", "queue_position": n} for n in range(1, 10)]
    snap = P.Snapshot(reachable=True, jobs_known=True, jobs=P.read_jobs({"jobs": rows}))
    st = P.PanelState()
    P.choose(snap, st, -1)
    assert st.chosen == "osm:9", "Shift-Tab starts from the last one"
    lines, btns = P.build_screen(snap, 80, st, "u", 100.0, height=20)
    marked = [n for n, (t, s) in enumerate(lines) if s == "chosen"]
    assert len(lines) == 20 and len(marked) == 1 and "Region 9" in lines[marked[0]][0], "shown even when there is not room for all"
    assert st.job_lines[marked[0]] == "osm:9", "a click on the line finds the job"
    assert [b.action for b in btns][:2] == ["earlier", "cancel"] and btns[0].row < next(b for b in btns if b.action == "open").row
    for key, action in (("+", "earlier"), ("x", "cancel"), ("X", "cancel"), ("r", "other"), ("a", "other"), ("s", "stop"), ("m", "speed")):
        assert P.key_action(ord(key), btns) == action, key
    P.choose(snap, st, 1)
    assert st.chosen is None, "past the end, none is chosen"
    idle = P.Snapshot(reachable=True, jobs_known=True, jobs=P.read_jobs({"jobs": [{"id": "import-queue", "kind": "import", "label": "I", "state": "running"}]}))
    P.choose(idle, st, 1)
    assert st.chosen is None and "Tab" not in "".join(t for t, _ in P.build_screen(idle, 80, st, "u", 1.0)[0]), "nothing can be done with it here"
    _, btns = P.build_screen(snap, 80, st, "u", 100.0, height=20)
    assert "cancel" not in [b.action for b in btns]


def test_no_control_is_offered_on_a_list_that_is_not_the_present_one():
    rows = {"jobs": [{**_DUMP, "state": "running"}]}
    for kw in ({"locked": True}, {"jobs_at": 90.0}, {"reachable": False}):
        snap = P.Snapshot(**{"reachable": True, "jobs_known": True, "jobs": P.read_jobs(rows), **kw})
        _, btns = P.build_screen(snap, 100, _control_state("dump:enwiki:pages"), "u", 100.0)
        assert "halt-pause" not in [b.action for b in btns], kw


def test_the_job_lists_say_whether_a_resume_is_on_the_approved_transport(tmp_path, monkeypatch):
    from src.geo.osm_downloads import OsmDownloadEntry, OsmDownloadManager
    from src.safety import transport_watch as W
    from src.wiki.dumps import DownloadEntry, DumpDownloadManager

    now = {"id": W.DIRECT}
    monkeypatch.setattr(W, "_id_now", lambda: now["id"])
    dumps, maps = DumpDownloadManager(base_dir=tmp_path / "d"), OsmDownloadManager(base_dir=tmp_path / "m")
    dumps._entries["enwiki:pages-articles"] = DownloadEntry(key="enwiki:pages-articles", wiki="enwiki", kind="pages-articles", url="https://example.org/x", dest="x",
                                                  status="paused", queued_mode=W.DIRECT)
    maps._entries["be"] = OsmDownloadEntry(key="be", code="be", name="Belgium", url="https://example.org/y", dest="y",
                                           status="paused", queued_mode=W.DIRECT)
    for transport, approved in ((W.DIRECT, True), ("protected:abc", False), (W.UNKNOWN, False)):
        now["id"] = transport
        assert dumps.list()[0]["resume_as_approved"] is approved, transport
        assert maps.list()[0]["resume_as_approved"] is approved, transport
    # and the Resume itself says what became of it, which is what "Resumed." rests on
    from src.api import jobs as J

    monkeypatch.setattr("src.wiki.dumps.get_manager", lambda: dumps)
    monkeypatch.setattr("src.geo.osm_downloads.get_manager", lambda: maps)
    now["id"] = "protected:abc"
    for job in ("dump:enwiki:pages-articles", "osm:be"):
        answer = J.resume_job(job)
        assert answer["status"] == "queued" and answer["held_by"], (job, answer)
    src = (REPO / "src" / "api" / "jobs.py").read_text(encoding="utf-8")
    assert src.count('"resume_as_approved": bool(e.get("resume_as_approved"))') == 2, "both job lists pass it on"


_REFRESH, _ACT = P.refresh, P.do_action


class _LoopScreen:
    """A terminal with a clock of its own: ``keys`` are ``(second, key)``, a read of the app takes ``slow`` seconds, and what is typed
    during it waits in the queue, as in a real one. Runs the panel's own loop."""

    def __init__(self, monkeypatch, jobs, keys, slow=0.0, until=25.0, size=(30, 100), answers=None, becomes=None):
        self.at, self.keys, self.size, self.sent, self.slow, self.jobs = 1000.0, sorted(((1000.0 + t, k) for t, k in keys), key=lambda e: e[0]), size, [], slow, jobs
        self.answers, self.becomes = answers or {}, becomes
        self.frames: list[tuple[float, list[str]]] = []
        monkeypatch.setattr(P, "time", SimpleNamespace(monotonic=lambda: self.at, time=lambda: self.at, strftime=lambda *_a: "00:00:00",
                                                       localtime=lambda *_a: None))
        fake = SimpleNamespace(curs_set=lambda _n: None, mousemask=lambda _m: None, mouseinterval=lambda _n: None, flushinp=self.flush,
                               getmouse=lambda: self.mouse, KEY_MOUSE=409, KEY_RESIZE=410, KEY_BTAB=353, KEY_UP=259, KEY_DOWN=258, KEY_PPAGE=339,
                               KEY_NPAGE=338, KEY_HOME=262, KEY_END=360, BUTTON1_PRESSED=2, BUTTON4_PRESSED=65536, BUTTON5_PRESSED=2097152)
        monkeypatch.setattr(P, "curses", fake)
        monkeypatch.setattr(P, "_attrs", lambda: {})
        monkeypatch.setattr(P, "_draw", lambda _s, lines, *_a: self.frames.append((self.at, [t for t, _ in lines])))
        monkeypatch.setattr(P, "refresh", lambda session, now: _REFRESH(session, now, self.fetch))
        monkeypatch.setattr(P, "do_action", lambda *a, **kw: _ACT(*a, **kw, fetch=self.fetch, opener=lambda u: self.sent.append(u) or True))
        self.session = P.Session(1, "http://127.0.0.1:1/", P.ServerProcess(None), started=self.at)
        self.end = self.at + until
        P.run(self, self.session)

    def fetch(self, _port, method, path, _body=None, timeout=3.0):
        self.at += self.slow
        if method != "GET":
            self.sent.append(path)
        if self.becomes and self.at >= 1000.0 + self.becomes[0]:
            self.jobs = self.becomes[1]
        return {"/api/health": {"version": "1"}, "/api/jobs": {"jobs": self.jobs}, **self.answers}.get(path, {"ok": True})

    def flush(self):
        self.keys = [(t, k) for t, k in self.keys if t > self.at]

    def getch(self):
        if self.at > self.end:
            self.session.stopping[0] = True
        if self.keys and self.keys[0][0] <= self.at + 0.25:
            t, k = self.keys.pop(0)
            self.at = max(self.at, t)
            if isinstance(k, tuple):
                self.mouse = (0, k[1], k[0], 0, 2)
                return 409
            return ord(k) if isinstance(k, str) else k
        self.at += 0.25
        return -1

    def getmaxyx(self):
        return self.size

    def keypad(self, _on):
        pass

    timeout = keypad


_WAITING = {**_OSM, "state": "queued", "queue_position": 1}
_CANCELLED = "/api/jobs/osm:be/cancel"


def _hold(key, start, seconds, delay, every=0.03):
    return [(start, key)] + [(start + delay + n * every, key) for n in range(int((seconds - delay) / every))]


@pytest.mark.parametrize("key", ["x", "s"])
@pytest.mark.parametrize("delay", [0.25, 0.5, 0.66, 1.0, 1.2, 2.0, 5.0])
@pytest.mark.parametrize("slow", [0.0, 0.1, 0.7])
def test_a_held_key_never_answers_its_own_question(monkeypatch, key, delay, slow):
    for every in (0.03, 0.26, 0.31, 0.7, 1.3, 2.5):  # any keyboard setting
        s = _LoopScreen(monkeypatch, [_WAITING], [(6.0, "\t"), *_hold(key, 8.0, 12.0, delay, every)], slow=slow, until=25.0)
        assert s.sent == [], (every, s.sent)


def test_no_timing_of_the_keys_and_clicks_that_ask_ever_answers(monkeypatch):
    built, build = [], P.build_screen
    monkeypatch.setattr(P, "build_screen", lambda *a, **kw: built.append(build(*a, **kw)) or built[-1])
    _LoopScreen(monkeypatch, [_WAITING], [(2.5, "\t")], until=5.0)
    places = [(b.row, b.col + 1) for b in built[-1][1] if b.action in ("stop", "cancel")]
    assert len(places) == 2
    rnd = random.Random(1255)
    for _ in range(150):
        at, keys = 7.0, [(6.0, "\t")]
        while at < 24.0:
            keys.append((at, rnd.choice(["x", "s", "X", "S", *places])))
            at += rnd.choice([0.01, 0.1, 0.3, 0.6, 1.0, 1.2, 3.0]) * rnd.uniform(0.9, 1.1)
        assert _LoopScreen(monkeypatch, [_WAITING], keys, slow=rnd.choice([0.0, 0.1, 0.4])).sent == [], keys


@pytest.mark.parametrize("slow", [0.0, 0.05, 0.4, 1.0])
def test_a_yes_answers_also_when_the_app_is_slow(monkeypatch, slow):
    answered = 0
    for start in range(20):
        first = 9.0 + start * 0.37
        for gap in (0.6, 1.4, 4.9):
            s = _LoopScreen(monkeypatch, [_WAITING], [(first, "s"), (first + gap, "y")], slow=slow)
            asked = next((t - 1000.0 for t, f in s.frames if any("Stop the app?" in ln for ln in f)), 99.0)
            if asked < first + gap - 0.35:  # else the first press fell in a read of the app that froze the screen, and no question was up
                answered += 1
                assert s.sent == ["/api/system/shutdown"], (first, gap, "a busy app is when Stop is wanted: the answer is not lost to a read")
    assert answered > 20
    if slow < 0.1:
        assert _LoopScreen(monkeypatch, [_WAITING], [(6.0, "\t"), (8.0, "x"), (9.0, "Y")], slow=slow).sent == [_CANCELLED]
        early = _LoopScreen(monkeypatch, [_WAITING], [(6.0, "\t"), (8.0, "x"), (8.1, "y")], slow=slow, until=9.0)
        assert early.sent == [] and early.session.state.ask_until > 1009.0, "typed before the question could be read: still a question"
        assert _LoopScreen(monkeypatch, [_WAITING], [(6.0, "\t"), (8.0, "x"), (8.1, "y"), (9.5, "y")], slow=slow).sent == [_CANCELLED]
    assert _LoopScreen(monkeypatch, [_WAITING], [(6.0, "\t"), *_hold("y", 7.0, 6.0, 0.5)], slow=slow).sent == [], "a yes to nothing"
    assert _LoopScreen(monkeypatch, [_WAITING], [(6.0, "s"), (6.0 + P.STOP_CONFIRM_S + 1.0, "y")], slow=slow).sent == [], "too late"


def test_any_other_key_the_same_one_a_click_and_esc_withdraw_the_question_and_do_nothing_else(monkeypatch):
    for ask in ([(6.0, "\t"), (8.0, "x")], [(8.0, "s")]):
        for undo in ("q", "o", "p", "m", "x", "s", "\t", 27, (0, 0)):
            s = _LoopScreen(monkeypatch, [_WAITING], [*ask, (9.5, undo), (11.0, "y")])
            assert s.sent == [], undo
            assert max(s.session.state.ask_until, s.session.state.stop_confirm_until) == 0.0, undo
        kept = _LoopScreen(monkeypatch, [_WAITING], [*ask, (9.5, 259), (11.0, "y")])
        assert len(kept.sent) == 1, "an arrow scrolls the log: the question stays"


def test_a_question_is_answered_only_while_it_is_whole_on_the_screen(monkeypatch):
    """In a window too small for it, s then y stopped the app with nothing said (security read of 0eb9624c)."""
    asks = {"cancel": [(6.0, "\t"), (8.0, "x"), (9.0, "y")], "stop": [(8.0, "s"), (9.0, "y")]}
    seen = set()
    for control, keys in asks.items():
        for height in (3, 5, 6, 7, 8, 9, 10, 12, 16, 24):
            for width in (12, 24, 40, 80):
                s = _LoopScreen(monkeypatch, [_WAITING], keys, until=12.0, size=(height, width))
                asked, answer = ("CancelBelgium?", "keepsit.") if control == "cancel" else ("Stoptheapp?", "keycancels.")
                on_screen = ["".join("".join(f[:height]).split()) for t, f in s.frames if 1008.0 < t <= 1009.0]
                drawn = any(asked in f and "Typeytoconfirm." in f and answer in f for f in on_screen)
                assert bool(s.sent) == drawn, (control, height, width, s.sent)
                seen.add((control, drawn))
    assert len(seen) == 4


@pytest.mark.parametrize("code", CODES)
def test_the_stop_question_is_whole_in_an_ordinary_window(code):
    P.set_language(P.L.choose(code)[0])
    try:
        jobs = [P.Job(f"k{n}", f"A job with a rather long name, number {n}", "running", percent=4.0, id=f"k{n}") for n in range(5)]
        for size in ((24, 80), (20, 60), (24, 50)):
            st = P.PanelState(stop_confirm_until=200.0)
            P.build_screen(_snap(jobs=jobs), size[1], st, "http://127.0.0.1:8000/", 100.0, height=size[0], windows=False)
            assert st.question_shown, size
    finally:
        P.set_language(P.L.choose("en")[0])


def test_a_yes_typed_too_early_and_held_does_not_confirm(monkeypatch):
    for delay in (0.25, 0.5, 1.0):
        s = _LoopScreen(monkeypatch, [_WAITING], [(8.0, "s"), *_hold("y", 8.1, 5.0, delay)], until=13.0)
        assert s.sent == [], delay


def test_a_yes_held_since_before_the_question_does_not_confirm(monkeypatch):
    built, build = [], P.build_screen
    monkeypatch.setattr(P, "build_screen", lambda *a, **kw: built.append(build(*a, **kw)) or built[-1])
    _LoopScreen(monkeypatch, [], [], until=5.0)
    stop = next((b.row, b.col + 1) for b in built[-1][1] if b.action == "stop")
    for delay in (0.5, 0.66, 1.0):
        s = _LoopScreen(monkeypatch, [], [*_hold("y", 8.0, 5.0, delay), (8.1, stop)], until=13.0)  # asked with the mouse while y is down
        assert s.sent == [], delay
        s = _LoopScreen(monkeypatch, [], [(8.0, "s"), *_hold("y", 8.1, 5.0, delay), (8.3, 410), (8.35, 259)], until=13.0)  # resized, scrolled
        assert s.sent == [], delay


def test_a_key_held_to_withdraw_does_not_go_on_to_act(monkeypatch):
    collecting = {"/api/scheduler/status": {"online": True, "running": True}}
    for key in "poml":
        for delay in (0.25, 0.5, 1.0):
            s = _LoopScreen(monkeypatch, [_WAITING], [(6.0, "s"), *_hold(key, 8.0, 5.0, delay)], until=14.0, answers=collecting)
            assert s.sent == [] and s.session.state.stop_confirm_until == 0.0, (key, delay)
    s = _LoopScreen(monkeypatch, [], [(6.0, "s"), (8.0, "p"), (9.5, "p")], answers=collecting)
    assert s.sent == ["/api/scheduler/stop"], "pressed again, it acts"


def test_a_key_held_past_its_question_leaves_it_open_and_an_unknown_key_does_nothing(monkeypatch):
    s = _LoopScreen(monkeypatch, [_WAITING], _hold("s", 8.0, 2.0, 0.25), until=11.0)
    assert s.sent == [] and s.session.state.stop_confirm_until > s.at
    for letter in "op":  # a key this terminal does not know arrives as Esc and letters: Esc withdraws the question, the letters are not controls
        s = _LoopScreen(monkeypatch, [_WAITING], [(8.0, "s"), (9.0, 27), (9.0, "["), (9.0, letter)])
        assert s.sent == [] and s.session.state.stop_confirm_until == 0.0


def test_tab_a_click_and_esc_choose_and_let_go_in_the_real_loop(monkeypatch):
    other = {**_OSM, "id": "osm:fr", "label": "France", "state": "queued", "queue_position": 2}
    assert _LoopScreen(monkeypatch, [_WAITING, other], [(6.0, "\t")]).session.state.chosen == "osm:be"
    assert _LoopScreen(monkeypatch, [_WAITING, other], [(6.0, 353)]).session.state.chosen == "osm:fr"
    assert _LoopScreen(monkeypatch, [_WAITING, other], [(6.0, "\t"), (7.0, 27)]).session.state.chosen is None
    line = next(n for n, t in enumerate(_LoopScreen(monkeypatch, [_WAITING, other], []).frames[-1][1]) if "France" in t)
    assert _LoopScreen(monkeypatch, [_WAITING, other], [(6.0, (line, 5))]).session.state.chosen == "osm:fr"
    unknown = _LoopScreen(monkeypatch, [_WAITING], [(6.0, "\t"), (7.0, 27), (7.0, "["), (7.0, "x")])
    assert unknown.session.state.ask_until == 0.0, "a key the terminal does not know arrives as Esc and letters: they are not controls"


def test_a_click_meant_for_the_screen_before_is_dropped(monkeypatch):
    running = {**_DUMP, "state": "running"}
    paused = [{**_DUMP, "state": "paused"}]
    drawn, build = [], P.build_screen

    def building(*a, **kw):
        lines, buttons = build(*a, **kw)
        drawn.append((a[4] - 1000.0, {b.action: (b.row, b.col + 1) for b in buttons}))
        return lines, buttons

    monkeypatch.setattr(P, "build_screen", building)
    _LoopScreen(monkeypatch, [running], [(6.0, "\t")], slow=0.1, until=15.0, becomes=(8.1, paused))
    pause = next(b["halt-pause"] for _, b in drawn if "halt-pause" in b)
    changed, resume = next((t, b["resume"]) for t, b in drawn if "resume" in b)
    assert pause == resume, "the two take the same place"
    sent = [_LoopScreen(monkeypatch, [running], [(6.0, "\t"), (changed + after, pause)], slow=0.1, until=15.0, becomes=(8.1, paused)).sent
            for after in (-0.05, 0.5)]
    assert sent[0] == [], "clicked while the list was being read, on the button that was still drawn"
    assert len(sent[1]) == 1, "clicked once it could be seen"


def test_a_double_click_asks_once_and_the_question_stays(monkeypatch):
    built, build = [], P.build_screen
    monkeypatch.setattr(P, "build_screen", lambda *a, **kw: built.append(build(*a, **kw)) or built[-1])
    _LoopScreen(monkeypatch, [], [], until=5.0)
    stop = next((b.row, b.col + 1) for b in built[-1][1] if b.action == "stop")
    s = _LoopScreen(monkeypatch, [], [(8.0, stop), (8.15, stop)], until=10.0)
    assert s.sent == [] and s.session.state.stop_confirm_until > s.at
    assert _LoopScreen(monkeypatch, [], [(8.0, stop), (8.15, stop), (9.5, "y")]).sent == ["/api/system/shutdown"]


def test_the_apps_own_words_cannot_move_the_cursor_either():
    bad = "a\x1b[2J\u202eb\nc\x00"
    answers = {"/api/health": {"version": bad}, "/api/scheduler/status": {"online": True, "running": True, "phase": bad},
               "/api/jobs": {"jobs": [{"id": "x", "kind": "x", "label": "L", "state": "run" + bad, "progress": {"done": 1, "total": 2, "unit": bad}}]}}
    session = P.Session(1, "http://127.0.0.1:1/", P.ServerProcess(None), started=0.0)
    P.refresh(session, 0.0, lambda _p, _m, path, _b=None, timeout=3.0: answers.get(path))
    snap = session.snap
    shown = [snap.version, snap.collect_phase, *(w for j in snap.jobs for w in (j.state, j.unit))]
    assert snap.version and len(snap.jobs) and all(not set(w) & set("\x1b\u202e\n\x00") for w in shown), shown
    assert snap.collect_phase, "the phase was read"


def test_keys_typed_for_the_list_before_do_not_act_on_another_job(monkeypatch):
    first, second = {**_DUMP, "state": "running"}, {**_OSM, "state": "running"}
    frames = _LoopScreen(monkeypatch, [first, second], [], slow=0.1, until=15.0, becomes=(9.0, [second])).frames
    gone = next(t for t, lines in frames if t > 1009.0 and f"  {first['label']}" not in lines) - 1000.0
    for typed, sent in ((8.0, 1), (gone - 0.05, 0), (gone + 0.5, 1)):  # on a list that stands, during the read in which the first job goes, after it
        s = _LoopScreen(monkeypatch, [first, second], [(typed, "\t"), (typed + 0.01, "a")], slow=0.1, until=15.0, becomes=(9.0, [second]))
        assert len(s.sent) == sent, (typed, s.sent)


def test_a_stop_goes_to_the_run_that_was_named_and_a_repaired_store_is_said():
    row = {"id": "task:3", "kind": "x", "label": "Summarizing 3", "state": "running", "actions": ["stop"]}
    st, sent = _act("halt", row, yes=True, fresh={"jobs": [{**row, "label": "Translating 900"}]})
    assert sent == [] and "changed in the meantime" in st.notice
    row = {"id": "llm-bulk-queue", "kind": "llm-bulk-queue", "label": "3 waiting", "state": "paused", "actions": ["resume", "cancel"]}
    assert len(_act("cancel", row, yes=True)[1]) == 1
    st, sent = _act("cancel", row, yes=True, fresh={"jobs": [{**row, "label": "5 waiting"}]})
    assert sent == [] and "changed in the meantime" in st.notice
    f = lambda _p, method, _path, body=None, timeout=3.0: {"collect_rate_mode": "target" if method == "PUT" else "maximum", "reset": ["x"]}  # noqa: E731
    st = P.PanelState()
    P.do_action("speed", st, P.Snapshot(reachable=True), 8000, "u", 100.0, fetch=f)
    assert "went back to their defaults" in st.notice


def test_a_held_control_is_sent_once(monkeypatch):
    fold = {"id": "keyword-fold", "kind": "keyword-fold", "label": "Fold", "state": "running", "actions": ["pause", "cancel"]}
    for slow in (0.0, 0.1):
        for delay in (0.25, 0.5, 1.0):
            s = _LoopScreen(monkeypatch, [fold], [(6.0, "\t"), *_hold("a", 8.0, 6.0, delay)], slow=slow, until=30.0)
            assert s.sent == ["/api/jobs/keyword-fold/cancel"]
            s = _LoopScreen(monkeypatch, [{**_DUMP, "state": "paused"}], [(6.0, "\t"), *_hold("r", 8.0, 6.0, delay)], slow=slow, until=30.0)
            assert len(s.sent) == 1 and s.sent[0].endswith("/tasks"), "one browser tab"
            assert len(_LoopScreen(monkeypatch, [], _hold("o", 8.0, 6.0, delay), slow=slow).sent) == 1
            s = _LoopScreen(monkeypatch, [], _hold("m", 8.0, 6.0, delay), slow=slow, answers={"/api/scheduler/config": {"collect_rate_mode": "maximum"}})
            assert s.sent == ["/api/scheduler/config"], "the speed is turned once, not there and back"


def test_a_late_pause_finds_nothing_to_pause_and_keeps_a_folds_place(monkeypatch):
    fold = {"id": "keyword-fold", "kind": "keyword-fold", "label": "Fold", "state": "running", "actions": ["pause"]}
    st, sent = _act("halt-pause", fold)
    assert sent == [("POST", "/api/jobs/keyword-fold/cancel", {"only": "pause"})] and st.notice == "Fold: Paused."
    st, _ = _act("halt-pause", fold, answers={"/api/jobs/keyword-fold/cancel": {"_error": 500}})
    assert len(_act("halt-pause", fold, state=st, now=101.0)[1]) == 1, "refused: asked again at once"
    from src.analytics import keyword_fold
    from src.api import jobs as J

    done = []
    for state in ("running", "paused", "error"):
        mgr = SimpleNamespace(status=lambda state=state: {"state": state}, pause=lambda: done.append("pause"), cancel=lambda: done.append("cancel"))
        monkeypatch.setattr(keyword_fold, "get_fold_manager", lambda mgr=mgr: mgr)
        J.cancel_job("keyword-fold", J.CancelJobBody(only="pause"))
    assert done == ["pause"], "one route pauses a running fold and drops the place of a stopped one: a Pause that comes late does neither"
    asyncio.run(J.cancel_job_route("keyword-fold", J.CancelJobBody(only="pause")))
    assert done == ["pause"], "the route passes it on"
    J.cancel_job("keyword-fold")
    assert done == ["pause", "cancel"], "Cancel is as before"


def test_what_cancel_says_is_what_the_server_did():
    st, _ = _act("cancel", _WAITING, yes=True)
    assert st.notice == "Belgium: Paused.", "a waiting download leaves the queue and can be resumed (jobs.py)"
    st, _ = _act("cancel", _WAITING, yes=True, answers={_CANCELLED: None})
    assert st.notice.startswith("No answer yet."), "a request that timed out may still be carried out"
    st, _ = _act("cancel", _WAITING, yes=True, answers={_CANCELLED: {"_error": 404}})
    assert st.notice.startswith("That did not go through.")


def test_the_speed_button_says_the_speed_the_app_now_has():
    for was, wanted, words in (("maximum", "target", "500 kbit/s target"), ("target", "maximum", "Maximum")):
        def fetch(_port, method, _path, body=None, timeout=3.0, was=was):
            return {"collect_rate_mode": was} if method == "GET" else dict(body)
        st = P.PanelState()
        P.do_action("speed", st, P.Snapshot(reachable=True), 8000, "u", 100.0, fetch=fetch)
        assert words in st.notice, wanted


def test_a_long_reason_leaves_a_line_for_the_step_an_import_is_at():
    jobs = [P.Job("osm-map", "Bavaria", "queued", why=P._HELD_BY["proxy"]), P.Job("import", "Import", "running", detail="phase 2 of 5")]
    rows = [t.strip() for t, _ in P.job_rows(jobs, 60, 5)]
    assert len(rows) == 5 and "phase 2 of 5" in rows and any(t.endswith("…") for t in rows), rows


@pytest.mark.parametrize("code", CODES)
def test_a_chosen_job_is_on_the_screen_or_nothing_is_offered_on_it_and_the_question_is_whole(code):
    P.set_language(P.L.choose(code)[0])
    try:
        rows = [{**_OSM, "id": f"osm:{n}", "label": f"English/French Wikipedia — articles dump, part {n} of a long name", "state": "queued",
                 "queue_position": n} for n in range(1, 7)]
        snap = P.Snapshot(reachable=True, jobs_known=True, jobs=P.read_jobs({"jobs": rows}))
        for width in (50, 60, 80, 100):
            for height in range(12, 27):
                st = P.PanelState(chosen="osm:4", ask="cancel", ask_job=("osm:4", rows[3]["label"]), ask_until=200.0)
                lines, btns = P.build_screen(snap, width, st, "http://127.0.0.1:8000/", 100.0, height=height, windows=False)
                offered = "cancel" in [b.action for b in btns]
                drawn = any(s == "chosen" for _, s in lines)
                assert drawn or not offered, (width, height)
                if height >= 18:
                    assert len(lines) == height and offered, (width, height)
                    asked = " ".join(t for t, s in lines if s == "warn")
                    tail = P._t("Cancel {job}? Type y to confirm. Any other key keeps it.").split("{job}")[1][-12:]
                    assert "".join(tail.split()) in "".join(asked.split()), (width, height, asked)
                for b in btns:
                    assert b.row < len(lines), (width, height, b.action)
    finally:
        P.set_language(P.L.choose("en")[0])


def test_a_long_answer_is_wrapped_so_its_address_can_be_read():
    snap = P.Snapshot(reachable=True, jobs_known=True)
    said = "Could not open a browser. Open this address yourself: http://127.0.0.1:8000/?resume=dump%3Aenwiki%3Apages-articles-multistream"
    lines, _ = P.build_screen(snap, 60, P.PanelState(notice=said, notice_until=200.0), "u", 100.0, height=24)
    assert "multistream" in "".join(t for t, s in lines if s == "warn")


# --------------------------------------------------------------------------- the audit of 28 December: rows 1669 and 1670


def _modes(fd: int) -> list:
    """The terminal's settings, without the mark macOS sets by itself when line input returns (PENDIN: what was typed is read again)."""
    import termios

    got = termios.tcgetattr(fd)
    if sys.platform == "darwin":
        got[3] &= ~0x20000000
    return got


#: No other panel of this computer is on this port, and two runs of these tests do not see each other's.
_WATCHED_PORT = str(20000 + os.getpid() % 10000)


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_the_held_messages_are_written_on_the_ordinary_screen_not_on_the_panels_own(server, monkeypatch):
    """Row 1669: the server was asked for its held lines while the panel's screen was still up, wrote them there, and leaving that screen
    took them away: "Server messages" said they appear below and showed nothing."""
    import pty

    master, slave = pty.openpty()
    plain_get = _H.do_GET

    def get(self):
        if self.headers.get("X-OO-Panel") == "messages":
            os.write(slave, b"HELD-LINE\r\n")  # what the real server does before it answers: both write to one terminal
        plain_get(self)

    monkeypatch.setattr(_H, "do_GET", get)
    env = dict(os.environ, TERM="xterm-256color", PYTHONPATH=str(REPO), OO_PANEL_LANG="en")
    proc = subprocess.Popen([sys.executable, "-m", "src.tui.panel", "--port", str(server), "--server-pid", str(os.getpid())],
                            cwd=str(REPO), env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
    try:
        _read_until(master, b"Stop app", 20)
        os.write(master, b"l")
        out = _read_until(master, b"HELD-LINE", 10)
        if b"appear below" not in out:
            out += _read_until(master, b"appear below", 10)
        left = out.rfind(b"\x1b[?1049l")
        assert left >= 0 and b"HELD-LINE" in out, out[-1500:]
        assert left < out.index(b"appear below") < out.index(b"HELD-LINE"), "after the panel's screen is left, under the line that says so"
        os.write(master, b"x")
        _read_until(master, b"Stop app", 10)
        proc.send_signal(signal.SIGINT)
        assert _wait_reading(proc, master, 15)[0] == 0
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        os.close(slave)
        os.close(master)


def test_a_terminal_that_cannot_be_put_back_while_the_panel_ends_is_not_told_as_repeated_errors(monkeypatch, capsys):
    """Row 1670: Ctrl-C asked it to end, curses failed putting the terminal back, and the window said "stopped after repeated errors"."""
    def wrapper(fn, session):
        session.drawn = True
        session.stopping[0] = True  # what the signal handler sets
        raise P.CursesError("endwin")

    put_back: list = []
    monkeypatch.setattr(P, "_put_back", put_back.append)
    monkeypatch.setattr(P, "_terminal_mode", lambda: "as found")
    assert _main_with_wrapper(monkeypatch, wrapper) == 0
    assert put_back and set(put_back) == {"as found"}, "and the terminal is still put back"
    said = capsys.readouterr()
    assert "repeated errors" not in said.err + said.out


@posix_only
@pytest.mark.skipif(P.curses is None, reason="no curses")
def test_the_terminal_is_put_back_even_when_curses_could_not():
    import pty

    master, slave = pty.openpty()
    try:
        before = _modes(slave)
        code = ("import sys, termios, tty\nfrom src.tui import panel as P\nm = P._terminal_mode()\ntty.setraw(0)\n"
                "assert termios.tcgetattr(0) != m\nP.curses = None\nP._put_back(m)\n"
                "import signal\nassert signal.getsignal(signal.SIGTTOU) is signal.SIG_IGN, 'or it is stopped when it is not in front'\n")
        done = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), stdin=slave, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        assert _modes(slave) == before
    finally:
        os.close(slave)
        os.close(master)


@posix_only
def test_ctrl_c_in_a_window_that_only_watches_waits_for_the_panel_to_put_the_terminal_back(tmp_path):
    """Row 1670: this launcher had no trap there, ended at once on Ctrl-C and gave the terminal to the shell while the panel was restoring it."""
    root, env = _tree_with_panel(tmp_path, 'trap "sleep 0.7; : > \\"$OO_TEST_PANEL_ARGS.back\\"; exit 0" TERM\n: > "$OO_TEST_PANEL_ARGS.up"\n'
                                           "while :; do sleep 0.1; done\n")
    Path(env["OO_TEST_CURLCOUNT"]).write_text("1\n", encoding="utf-8")  # an app is already running: this window watches it
    env["OO_PORT"] = _WATCHED_PORT
    proc, master = _launch(root, env)
    try:
        assert _wait_file(Path(env["OO_TEST_PANEL_ARGS"] + ".up"), 20), "the panel is shown"
        os.killpg(proc.pid, signal.SIGINT)  # what the terminal does on Ctrl-C: everyone in the window gets it
        assert _wait_reading(proc, master, 20)[0] == 0
        assert Path(env["OO_TEST_PANEL_ARGS"] + ".back").exists(), "the window ended before its panel"
    finally:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        os.close(master)


_SHOW_MODES = "import sys, termios; m = termios.tcgetattr(0); m[3] &= ~0x20000000 if sys.platform == 'darwin' else ~0; print(m)"  # as in _modes


@posix_only
def test_the_launcher_puts_the_terminal_back_after_a_panel_that_was_killed(tmp_path):
    import pty

    root, env = _tree_with_panel(tmp_path, "stty -echo -icanon\nkill -9 $$\n")
    Path(env["OO_TEST_CURLCOUNT"]).write_text("1\n", encoding="utf-8")
    env["OO_PORT"] = _WATCHED_PORT
    master, slave = pty.openpty()
    # The launcher runs inside a shell, as in a real window: macOS takes the terminal away when the first process of its session ends, and nobody
    # could read its settings then. The shell reads them before and after.
    was, now = tmp_path / "was", tmp_path / "now"
    show = f"{shlex.quote(sys.executable)} -c {shlex.quote(_SHOW_MODES)}"
    window = f"{show} > {shlex.quote(str(was))}; bash scripts/launch.sh; code=$?; {show} > {shlex.quote(str(now))}; exit $code"
    proc = subprocess.Popen(["bash", "-c", window], cwd=str(root), env=env, stdin=slave, stdout=slave,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        code, out = _wait_reading(proc, master, 20)
        assert code == 0
        assert Path(env["OO_TEST_PANEL_ARGS"]).exists(), "the panel was started"
        assert was.read_text(encoding="utf-8") == now.read_text(encoding="utf-8") != "", "the keys read as before"
        assert b"\x1b[?1049l" in out and b"\x1b[?25h" in out, "the ordinary screen and the cursor"
    finally:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        os.close(slave)
        os.close(master)


@posix_only
def test_a_window_closed_while_its_panel_is_up_still_records_how_the_server_ended(tmp_path):
    """The repair after a panel writes to the terminal; in a closed window that write fails, and it ended the launcher before its record."""
    from tests.test_exit_evidence import _exits

    root, env = _tree_with_panel(tmp_path, ': > "$OO_TEST_PANEL_ARGS.up"\n' + _WAIT_FOR_SERVER + "kill -9 $$\n",
                                 'trap "kill -9 \\$\\$" TERM HUP\nwhile [ ! -e "$OO_TEST_PANEL_ARGS.closed" ]; do sleep 0.1; done\nkill -9 $$\n')
    proc, master = _launch(root, env)
    try:
        assert _wait_file(Path(env["OO_TEST_PANEL_ARGS"] + ".up"), 20), "the panel is shown"
        _drain(master)
        os.close(master)
        Path(env["OO_TEST_PANEL_ARGS"] + ".closed").write_text("", encoding="utf-8")
        proc.wait(timeout=30)
        assert [r["status"] for r in _exits(root)] == [137]
    finally:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
