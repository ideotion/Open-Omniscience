"""Row 1337: airplane, Stop, the power button and the emergency wipe never wait behind other requests.

A plain ``def`` route runs on one of 40 threads that all requests share. With every one of them taken by a slow read, the four controls waited 31 s in a measured run, while the
app could still fetch. Here the 40 threads are really taken, for as long as the test wants, and each control must answer all the same; the kill switch must be set
before anything the control waits for. The other half (a press to go online that was still waiting loses to a later press to go offline, in both orders) and the one-at-a-time
article export are driven the same way. The browser's own six-connection limit is tests/oo_make_room_node_test.js.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import anyio.to_thread
import httpx
import pytest
from fastapi import HTTPException

import src.ingest as ingest
from src.api import action_token, control_lane, export_slots
from src.api.main import app
from tests.js_source_helper import function_source, object_literal
from tests.node_program import node_file

_ROOT = Path(__file__).resolve().parent.parent
_BASE = "http://127.0.0.1:8000"
_WAIT_S = 20.0  # far above what a control needs on a loaded machine; a control that waits for a thread never answers at all


@pytest.fixture(autouse=True)
def _quiet_app(monkeypatch):
    """No scheduler and no Wikipedia lane; the switch is left as it was found."""
    monkeypatch.setenv("OO_NO_SCHEDULER", "1")
    was = ingest.kill_switch_active()
    ingest.clear_kill_switch()
    yield
    if was:
        ingest.activate_kill_switch()
    else:
        ingest.clear_kill_switch()


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
        base_url=_BASE,
        headers={"Origin": _BASE, action_token.ACTION_TOKEN_HEADER: action_token.token()},
        timeout=None,
    )


class _EveryThreadTaken:
    """Every shared request thread blocked until the end of the block."""

    async def __aenter__(self):
        limiter = anyio.to_thread.current_default_thread_limiter()
        self._free = threading.Event()
        taken = threading.Semaphore(0)

        def hold() -> None:
            taken.release()
            self._free.wait(60)

        self._jobs = [asyncio.create_task(anyio.to_thread.run_sync(hold)) for _ in range(int(limiter.total_tokens))]
        while limiter.available_tokens:
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *exc):
        self._free.set()
        await asyncio.gather(*self._jobs)


async def _with_every_thread_taken(path: str, body: dict | None = None) -> httpx.Response:
    async with _EveryThreadTaken(), _client() as c:
        call = c.get(path) if body is None else c.post(path, json=body)
        return await asyncio.wait_for(call, _WAIT_S)


def test_the_harness_really_takes_every_thread():
    """Control: a plain route does wait, so an answer below means the control needed none of the shared threads."""

    async def run() -> None:
        async with _client() as c:
            async with _EveryThreadTaken():
                call = asyncio.ensure_future(c.get("/api/jobs"))
                await asyncio.sleep(0.5)
                assert not call.done()
            assert (await call).status_code == 200  # let finish: a cancelled one would stay listed as in flight for the tests after this one

    asyncio.run(run())


@pytest.mark.parametrize(("path", "body"), [("/api/system/network", {"online": False}), ("/api/system/network/offline", {}), ("/api/scheduler/stop", {}), ("/api/jobs/collect%3Acurrent/cancel", {})])
def test_going_offline_answers_with_every_thread_taken(path, body):
    r = asyncio.run(_with_every_thread_taken(path, body))
    assert r.status_code == 200, r.text
    assert ingest.kill_switch_active()


def test_going_online_the_state_and_the_token_answer_with_every_thread_taken():
    ingest.activate_kill_switch()
    r = asyncio.run(_with_every_thread_taken("/api/system/network", {"online": True}))
    assert r.json()["online"] is True and not ingest.kill_switch_active()
    assert asyncio.run(_with_every_thread_taken("/api/system/network")).json()["online"] is True
    assert asyncio.run(_with_every_thread_taken("/api/legal/action-token")).json()["token"] == action_token.token()


def test_the_power_button_answers_with_every_thread_taken(monkeypatch):
    import src.safety.shutdown as shutdown

    asked = []
    monkeypatch.setattr(shutdown, "request_shutdown", lambda *, confirm: asked.append(confirm) or {"stopping": True})
    r = asyncio.run(_with_every_thread_taken("/api/system/shutdown", {"confirm": True}))
    assert r.json() == {"stopping": True} and asked == [True]


@pytest.fixture
def _wipe(monkeypatch):
    """The erase itself replaced by one that records what was true when it began. No file is touched."""
    import src.safety as safety
    import src.safety.children as children

    seen: dict = {"ended": threading.Event()}

    def fake(*, confirm: bool) -> dict:
        seen["offline_at_start"] = ingest.kill_switch_active()
        if seen.get("fail"):
            raise RuntimeError("the erase failed")
        return {"files_wiped": 0}

    monkeypatch.setattr(safety, "panic_wipe", fake)
    monkeypatch.setattr(children, "end_every_child", seen["ended"].set)
    import src.api.safety as api

    yield seen
    api._PANIC_DONE.clear()


@pytest.mark.parametrize(("path", "body"), [("/api/safety/panic", {"confirm": True}), ("/api/safety/panic/confirmed", {})])
def test_the_wipe_answers_with_every_thread_taken_and_is_offline_before_the_erase(_wipe, path, body):
    r = asyncio.run(_with_every_thread_taken(path, body))
    assert r.status_code == 200 and r.json()["offline"] is True
    assert _wipe["offline_at_start"] is True
    assert _wipe["ended"].wait(_WAIT_S), "the wipe ends every child"


def test_a_wipe_that_fails_leaves_the_app_offline(_wipe):
    _wipe["fail"] = True

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=_BASE,
            headers={"Origin": _BASE, action_token.ACTION_TOKEN_HEADER: action_token.token()},
        ) as c:
            return await c.post("/api/safety/panic", json={"confirm": True})

    assert asyncio.run(run()).status_code == 500  # what the locked page reads as "accepted, then failed"
    assert ingest.kill_switch_active()
    from src.safety import children

    assert not children.may_start(), "no child that holds the library's text starts any more, until the app is opened again"


@pytest.mark.parametrize(
    ("headers", "body"),
    [({"Origin": "http://elsewhere.example"}, {"confirm": True}), ({action_token.ACTION_TOKEN_HEADER: "wrong"}, {"confirm": True}), ({}, {"confirm": False}), ({}, {})],
)
def test_a_refused_wipe_does_not_touch_the_network(_wipe, headers, body):
    async def run() -> httpx.Response:
        async with _client() as c:
            return await c.post("/api/safety/panic", json=body, headers=headers)

    assert asyncio.run(run()).status_code in (400, 403)
    assert not ingest.kill_switch_active() and "offline_at_start" not in _wipe
    from src.safety import children

    assert children.may_start()


# -- offline wins over an online asked for before it ------------------------------------------------------------------


def _lane_held(monkeypatch):
    """The control lane busy, so an online press waits for its turn. Returns the release."""
    lane = control_lane._Lane("test-lane", 1)
    monkeypatch.setattr(control_lane, "_IN_ORDER", lane)
    free = threading.Event()
    lane.submit(lambda: free.wait(60))
    return free


def test_an_offline_press_beats_an_online_press_still_waiting(monkeypatch):
    ingest.activate_kill_switch()
    free = _lane_held(monkeypatch)

    async def run():
        async with _client() as c:
            online = asyncio.ensure_future(c.post("/api/system/network", json={"online": True}))
            await asyncio.sleep(0.2)
            offline = asyncio.ensure_future(c.post("/api/system/network", json={"online": False}))
            await asyncio.sleep(0.2)
            assert ingest.kill_switch_active()
            free.set()
            return (await online).json(), (await offline).json()

    first, second = asyncio.run(run())
    assert first["online"] is False and second["online"] is False
    assert ingest.kill_switch_active()


def test_an_online_press_made_after_an_offline_one_wins(monkeypatch):
    """The other order: the offline press's own late work must not take a later, deliberate press back."""
    free = _lane_held(monkeypatch)

    async def run():
        async with _client() as c:
            offline = asyncio.ensure_future(c.post("/api/system/network", json={"online": False}))
            await asyncio.sleep(0.2)
            assert ingest.kill_switch_active()
            online = asyncio.ensure_future(c.post("/api/system/network", json={"online": True}))
            await asyncio.sleep(0.2)
            free.set()
            await offline
            return (await online).json()

    assert asyncio.run(run())["online"] is True
    assert not ingest.kill_switch_active()


@pytest.mark.parametrize(
    ("path", "body"),
    [("/api/system/unattended/start", {}), ("/api/scheduler/start", {}), ("/api/scheduler/run-now", {}), ("/api/system/egress-window", {"open": True})],
)
def test_every_other_way_online_loses_to_an_airplane_press_made_while_it_waited(path, body, monkeypatch):
    """These are plain routes: they wait for a shared thread, and the airplane press comes meanwhile."""
    from src.ingest import egress_window

    ingest.activate_kill_switch()

    async def run() -> None:
        async with _client() as c:
            async with _EveryThreadTaken():
                waiting = asyncio.ensure_future(c.post(path, json=body))
                await asyncio.sleep(0.3)
                assert not waiting.done()
                r = await asyncio.wait_for(c.post("/api/system/network", json={"online": False}), _WAIT_S)
                assert r.json()["online"] is False
            await asyncio.wait_for(waiting, _WAIT_S)

    try:
        asyncio.run(run())
        assert ingest.kill_switch_active()
        assert not egress_window.status()["open"]
    finally:
        egress_window.close_window()


def test_a_press_to_go_online_whose_page_has_dropped_it_opens_nothing(monkeypatch):
    """With the server's event loop stalled, a press on a connection already open can be read before an older one that came on a new connection, which then looks
    like a new, deliberate act. The page that pressed offline has closed that older one (``overtake`` in oo-token.js), so it opens nothing. Here the offline press is
    long done when the older request is read. A real server and real connections."""
    import uvicorn

    from src.api import scheduler

    started: list[bool] = []

    class _Scheduler:
        def start(self, *, gate) -> bool:
            started.append(True)
            return True

    monkeypatch.setattr(scheduler, "get_scheduler", _Scheduler)
    monkeypatch.setattr(scheduler, "_resume_wiki_lane", lambda: None)
    monkeypatch.setattr(scheduler, "_status_payload", dict)
    ingest.activate_kill_switch()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, loop="asyncio", lifespan="off", log_level="critical"))
    loops: list[asyncio.AbstractEventLoop] = []

    async def serve() -> None:
        loops.append(asyncio.get_running_loop())
        await server.serve()

    thread = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + _WAIT_S
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]

        def press_start() -> http.client.HTTPConnection:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_WAIT_S)
            conn.request("POST", "/api/scheduler/start", headers={"Origin": f"http://127.0.0.1:{port}", action_token.ACTION_TOKEN_HEADER: action_token.token()})
            return conn

        conn = press_start()  # an ordinary press goes online
        assert json.loads(conn.getresponse().read())["started"] is True
        conn.close()
        assert started and not ingest.kill_switch_active()

        started.clear()
        ingest.activate_kill_switch()
        loops[0].call_soon_threadsafe(time.sleep, 0.6)  # the stall: nothing of what follows is read before it ends
        time.sleep(0.2)
        press_start().close()
        time.sleep(2)
        assert ingest.kill_switch_active() and not started
    finally:
        server.should_exit = True
        thread.join(_WAIT_S)
    assert not thread.is_alive()


@pytest.mark.parametrize("way", ["/api/scheduler/start", "/api/scheduler/run-now", "/api/system/unattended/start", "/api/system/egress-window", "/api/diagnostics/release-run", "/api/diagnostics/release-run/resume"])
def test_every_way_online_the_page_drops_is_one_the_server_checks(way):
    """Each path of oo-token.js's OPENS looks at whether its page is still there."""
    page = (_ROOT / "src" / "static" / "oo-token.js").read_text(encoding="utf-8")
    assert f'"{way}": 1' in object_literal(page, "OPENS")
    from src.api import scheduler, system
    from src.api.diagnostics._base import router

    routes = [*scheduler.router.routes, *system.router.routes, *router.routes]
    route = next(r for r in routes if way.endswith(r.path) and r.path.count("/") > 1 and "POST" in r.methods)
    assert {d.call for d in route.dependant.dependencies} & {control_lane.refuse_if_gone, system._opening_asker_is_here}


def test_a_dropped_request_opens_nothing_and_a_request_to_close_is_never_refused_for_it(monkeypatch):
    """The two routes that both open and close look only when they are asked to open."""
    from src.ingest import egress_window

    @contextlib.asynccontextmanager
    async def gone(_request):
        raise HTTPException(status_code=499)
        yield

    async def press(path: str, body: dict) -> int:
        async with _client() as c:
            return (await c.post(path, json=body)).status_code

    monkeypatch.setattr(control_lane, "while_asked", gone)
    ingest.activate_kill_switch()
    try:
        assert asyncio.run(press("/api/system/network", {"online": True})) == 499
        assert asyncio.run(press("/api/system/egress-window", {"open": True})) == 499
        assert ingest.kill_switch_active() and not egress_window.status()["open"]
        assert asyncio.run(press("/api/system/network", {"online": False})) == 200
        assert asyncio.run(press("/api/system/egress-window", {"open": False})) == 200
    finally:
        egress_window.close_window()


def test_another_site_s_export_is_refused_before_anything_that_needs_a_thread():
    import inspect

    from src.api.cross_site import refuse_cross_site_get
    from src.api.main import export_articles

    waited_for = [p.default.dependency for p in inspect.signature(export_articles).parameters.values() if hasattr(p.default, "dependency")]
    assert waited_for[0] is refuse_cross_site_get, "FastAPI asks them in this order"


def test_an_airplane_press_while_the_unattended_run_starts_arms_nothing(monkeypatch):
    from fastapi import HTTPException

    from src.api import system
    from src.monitoring import expedition

    ingest.activate_kill_switch()
    monkeypatch.setattr(ingest, "note_operator_crossed_online", ingest.activate_kill_switch)
    monkeypatch.setattr(expedition, "arm", lambda **_k: pytest.fail("armed although the app was sent offline"))
    with pytest.raises(HTTPException) as refused:
        system.unattended_start({})
    assert refused.value.status_code == 409 and ingest.kill_switch_active()


def test_a_wipe_finishes_also_when_the_server_was_started_another_way(tmp_path):
    """``python -m uvicorn`` never reaches ``serve``'s own wait: the lanes' threads are daemons, so Python itself has to be told to wait."""
    done = tmp_path / "erased"
    program = (
        "import sys, time; from pathlib import Path; from src.api import control_lane\n"
        "control_lane._WIPE.submit(lambda: (time.sleep(1.5), Path(sys.argv[1]).write_text('x', encoding='utf-8')))\n"
    )
    out = subprocess.run([sys.executable, "-c", program, str(done)], cwd=_ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0 and done.exists(), out.stderr
    assert "still erasing" in out.stdout


def test_a_consent_given_hours_ago_loses_to_an_airplane_press_made_since(monkeypatch, tmp_path):
    """The release run asks to go online when it is started and does so after its backup and restore, on a thread of its own."""
    from src.monitoring import release_run as rr

    ingest.activate_kill_switch()
    run = rr._Run(rr.RunParams(str(tmp_path), "p"))
    ingest.activate_kill_switch()  # the airplane press during phase 1
    with pytest.raises(rr._PhaseError) as refused:
        rr._arm_soak(run)
    assert refused.value.status == "refused" and ingest.kill_switch_active()

    run.press_epoch = ingest.kill_switch_epoch()  # no press since
    monkeypatch.setattr("src.api.system.arm_unattended", lambda _p, *, epoch: epoch)
    assert rr._arm_soak(run)["unattended"] == run.press_epoch
    assert not ingest.kill_switch_active()

    ingest.activate_kill_switch()
    ingest.clear_kill_switch()  # offline, then online again: the run still stays offline (row 1410), and the network as the person left it
    assert ingest.kill_switch_epoch() != run.press_epoch
    with pytest.raises(rr._PhaseError) as refused:
        rr._arm_soak(run)
    assert refused.value.status == "refused" and not ingest.kill_switch_active()

    ingest.activate_kill_switch()  # airplane mode is on when the next consent is given, and a changed fetch mode moves the count (row 1349): no press since
    run.press_epoch = ingest.kill_switch_epoch()
    ingest.note_transport_refusal()
    assert rr._arm_soak(run)["unattended"] == run.press_epoch


def test_a_press_while_the_release_run_is_going_online_is_a_refusal_not_an_error(monkeypatch, tmp_path):
    from src.api import system
    from src.monitoring import release_run as rr

    ingest.activate_kill_switch()
    run = rr._Run(rr.RunParams(str(tmp_path), "p"))
    goes_online = system.go_online_unless_stopped_since

    def pressed_right_after(epoch):
        out = goes_online(epoch)
        ingest.activate_kill_switch()
        return out

    monkeypatch.setattr(system, "go_online_unless_stopped_since", pressed_right_after)
    with pytest.raises(rr._PhaseError) as refused:
        rr._arm_soak(run)
    assert refused.value.status == "refused" and ingest.kill_switch_active()


def test_a_release_run_is_told_the_count_when_its_request_arrived(monkeypatch, tmp_path):
    import importlib

    from src.monitoring import release_run as rr

    told: list = []
    route = importlib.import_module("src.api.diagnostics.release_run")
    monkeypatch.setattr(route._RELEASE_RUN_JOB, "start", lambda **kw: told.append(kw["press_epoch"]) or {})
    monkeypatch.setattr("src.monitoring.p0_validation.validate_dest_dir", lambda _d: None)
    ingest.clear_kill_switch()  # the page goes online before it asks: with airplane mode on, both answer 409 (row 1410)
    with ingest.decided_at(41):
        route.release_run_start(route.ReleaseRunBody(dest_dir=str(tmp_path), passphrase="p"))
    monkeypatch.setattr(rr, "resume_preflight", lambda *a, **k: {})
    with ingest.decided_at(42):
        route.release_run_resume(route.ResumeBody(passphrase="p"))
    assert told == [41, 42]
    assert ingest.arrival_epoch() == ingest.kill_switch_epoch(), "outside, there is no earlier decision"


def test_a_slow_install_holds_only_the_answer_of_the_press_that_stopped_it(monkeypatch):
    """The offline answer waits up to 20 s for a stopping AI install; a later press to go online, a second airplane press's effect and the power button do not."""
    from src.api import system
    from src.llm import install_transport

    gone = threading.Event()
    monkeypatch.setattr(install_transport, "offline_answer_wait", lambda: not gone.wait(30) or True)
    monkeypatch.setattr(system, "system_shutdown", lambda _b: {"stopping": True})

    async def run() -> None:
        async with _client() as c:
            for path in ("/api/system/network", "/api/scheduler/stop", "/api/jobs/collect:current/cancel"):
                gone.clear()
                off = [asyncio.ensure_future(c.post(path, json={"online": False})) for _ in range(4)]
                async with asyncio.timeout(_WAIT_S):  # the first request of the process can take a while
                    while not ingest.kill_switch_active():
                        await asyncio.sleep(0.01)
                await asyncio.sleep(0.3)
                assert ingest.kill_switch_active() and not any(o.done() for o in off)
                on = await asyncio.wait_for(c.post("/api/system/network", json={"online": True}), _WAIT_S)
                assert on.json() == {"online": True}
                assert (await asyncio.wait_for(c.post("/api/system/shutdown", json={"confirm": True}), _WAIT_S)).json() == {"stopping": True}
                gone.set()
                for answer in await asyncio.gather(*off):
                    assert answer.json()["ai_install_still_running"] is True
                    assert answer.json().get("online", True) is True, "the state when it answers, not when it was asked"

    asyncio.run(run())


def test_a_wipe_still_erasing_when_the_server_ends_is_finished_first():
    """The lanes' threads are daemons, so the end of the process would cut an erase short; ``main()`` waits for it."""
    import re

    said: list[str] = []
    control_lane.finish_wipes(said.append)
    assert said == [], "without a wipe there is nothing to wait for"

    erasing, erased = threading.Event(), []

    def erase() -> None:
        erasing.set()
        time.sleep(1.0)
        erased.append(True)

    async def the_request_is_cancelled() -> None:
        press = asyncio.ensure_future(control_lane.wipe(erase))
        while not erasing.is_set():
            await asyncio.sleep(0.01)
        press.cancel()

    asyncio.run(the_request_is_cancelled())
    assert not erased
    def closed_terminal(text: str) -> None:
        said.append(text)
        raise BrokenPipeError

    control_lane.finish_wipes(closed_terminal)
    assert erased and len(said) == 1

    source = (_ROOT / "src/api/main.py").read_text(encoding="utf-8")
    serve = source[source.index("        uvicorn.run(\n") :]
    assert re.search(r"\n    finally:\n(?:        .*\n|\n)*?        control_lane\.finish_wipes\(", serve[: serve.index("\n\n\n")])


def test_the_late_half_of_going_offline_never_engages_the_switch():
    ingest.engage_kill_switch()
    ingest.clear_kill_switch()
    ingest.end_what_the_switch_stops()
    assert not ingest.kill_switch_active()


# -- the children -----------------------------------------------------------------------------------------------------


def _sleeper() -> subprocess.Popen:
    import sys

    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])


def test_airplane_ends_the_readers_of_fetched_documents_and_the_wipe_ends_them_all(monkeypatch):
    from src.ingest import pdf
    from src.safety import children

    fetched, own, workers = _sleeper(), _sleeper(), []
    monkeypatch.setattr(pdf, "_LIVE", {fetched: True, own: False})
    import src.analytics.reindex_parallel as rp

    monkeypatch.setattr(rp, "terminate_live_pools", lambda: workers.append("ended") or 0)
    monkeypatch.setattr(rp, "stop_forkserver", lambda: False)
    try:
        ingest.activate_kill_switch()
        assert fetched.wait(_WAIT_S) != 0
        time.sleep(0.2)
        assert own.poll() is None, "a person's own file is not fetched content"
        assert workers == [], "the re-index workers go on: they fetch nothing"
        children.end_every_child()
        assert own.wait(_WAIT_S) != 0 and workers == ["ended"]
        children.end_every_child()  # twice is fine
    finally:
        for p in (fetched, own):
            p.kill()
            p.wait()


def test_a_reader_that_waited_its_turn_while_the_app_went_offline_does_not_run():
    from src.ingest import pdf

    data = b"%PDF-1.4\n" + b"x" * 2000
    ingest.activate_kill_switch()
    assert pdf._refusal_reason(pdf._read_in_child(data, fetched=True)).startswith(pdf.REASON_READER_ENDED)
    own = pdf._refusal_reason(pdf._read_in_child(data, fetched=False)) or ""
    assert not own.startswith(pdf.REASON_READER_ENDED), "a file of the person's own is read offline as ever"


def test_an_import_under_way_starts_no_new_reader_after_a_wipe(monkeypatch, tmp_path):
    """The wipe ended the reader that ran, and the import went on to the next file with a new one: 28 of them in the 40 s after a real wipe's answer."""
    from src.ingest import pdf, pdf_import
    from src.safety import children

    paths = []
    for n in range(4):
        paths.append(tmp_path / f"{n}.pdf")
        paths[-1].write_bytes(b"%PDF-1.4\n" + b"x" * 2000)
    read: list[str] = []

    def wiped_during_the_second(session, *, filename, data, extractor, source):
        read.append(filename)
        if len(read) == 2:
            children.start_no_more()
            children.end_every_child()
        return {"status": "skipped", "filename": filename, "reason": "x"}

    monkeypatch.setattr(pdf_import, "ingest_pdf_bytes", wiped_during_the_second)
    tally = pdf_import.ingest_pdf_files(None, paths, extractor=object(), source=object())
    assert read == ["0.pdf", "1.pdf"]
    assert tally["received"] == tally["skipped"] == 4 and [r["reason"] for r in tally["results"][2:]] == [children.WIPED] * 2, "the rest are named, not forgotten"
    pdf_import.ingest_pdf_blobs(None, [("a.pdf", b"")], extractor=object(), source=object())
    assert len(read) == 2

    # a reader or a pool already on its way when the wipe came
    ended = pdf._refusal_reason(pdf._read_in_child(paths[0].read_bytes(), fetched=False))
    assert ended.startswith(pdf.REASON_READER_ENDED)
    import src.analytics.reindex_parallel as rp

    keeper = rp.DrainPool()
    with pytest.raises(rp.PoolUnavailable):
        keeper.acquire(n_workers=1, extractor_name="baseline", gazetteer=None)
    assert not rp._LIVE_POOLS
    from src.llm import ollama_lifecycle

    monkeypatch.setattr(ollama_lifecycle, "is_running", lambda *a, **k: False)
    monkeypatch.setattr(ollama_lifecycle, "binary_path", lambda: "/nowhere/ollama")
    with pytest.raises(ollama_lifecycle.OllamaLifecycleError, match="open the app again"):
        ollama_lifecycle.start()


def test_no_page_goes_to_the_ocr_engine_after_a_wipe(monkeypatch):
    import sys
    import types

    from src.ingest import pdf
    from src.safety import children

    pages: list[int] = []

    def engine(*_a, **_k):
        pages.append(1)
        children.start_no_more()  # the wipe comes while the first page is read
        raise RuntimeError("the engine was ended")

    class Document:
        def __init__(self, _data) -> None: ...
        def __len__(self) -> int:
            return 10
        def __getitem__(self, _n):
            return types.SimpleNamespace(render=lambda scale: types.SimpleNamespace(to_pil=lambda: None))
        def close(self) -> None: ...

    monkeypatch.setattr(pdf, "ocr_available", lambda: True)
    monkeypatch.setitem(sys.modules, "pypdfium2", types.SimpleNamespace(PdfDocument=Document))
    monkeypatch.setitem(sys.modules, "pytesseract", types.SimpleNamespace(image_to_data=engine, Output=types.SimpleNamespace(DICT="dict")))
    assert pdf.ocr_pdf(b"%PDF-1.4\n" + b"x" * 2000) == (None, pdf.REASON_READER_ENDED)
    assert pages == [1]


def test_a_child_that_just_ended_or_may_not_be_read_does_not_save_the_ones_after_it(monkeypatch):
    import psutil

    from src.safety import children

    killed: list[str] = []

    class Child:
        def __init__(self, name: str | Exception) -> None:
            self._name = name

        def name(self) -> str:
            if isinstance(self._name, Exception):
                raise self._name
            return self._name

        def kill(self) -> None:
            killed.append(str(self._name))

    monkeypatch.setattr(children, "_ENDERS", ())
    monkeypatch.setattr(psutil.Process, "children", lambda self, recursive=False: [Child(psutil.NoSuchProcess(1)), Child(psutil.AccessDenied(1)), Child("firefox"), Child("tesseract")])
    children.end_every_child()
    assert killed == ["tesseract"]


def test_an_ipcc_report_whose_reader_airplane_mode_ended_is_not_called_broken(monkeypatch):
    from src.ingest import ipcc_spm, pdf
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    ended = f"{pdf.REASON_READER_ENDED} (code -9)"
    monkeypatch.setattr(pdf, "extract_pdf_text", lambda *a, **k: ("", ended))
    assert ipcc_spm.ingest_spm(None, "wg3", b"%PDF")["reason"] == ended  # by itself: the file's own failure
    monkeypatch.setattr(pdf, "extract_pdf_text", lambda *a, **k: ingest.activate_kill_switch() or ("", ended))
    assert ipcc_spm.ingest_spm(None, "wg3", b"%PDF")["reason"] == NETWORK_REFUSED


def test_a_child_and_what_it_started_are_killed_together():
    import sys

    import psutil

    from src.safety.children import kill_tree

    parent = subprocess.Popen(
        [sys.executable, "-c", "import subprocess,sys,time; print(subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)']).pid, flush=True); time.sleep(120)"],
        stdout=subprocess.PIPE, text=True,
    )
    assert parent.stdout is not None
    below = psutil.Process(int(parent.stdout.readline()))
    kill_tree(parent)
    parent.wait(_WAIT_S)
    gone, alive = psutil.wait_procs([below], timeout=_WAIT_S)
    assert not alive or alive[0].status() == psutil.STATUS_ZOMBIE
    parent.stdout.close()
    kill_tree(parent)  # already gone: nothing is signalled, nothing raised
    kill_tree(None)


# -- one article export at a time, ended when its reader has gone -------------------------------------------------------


def test_a_second_article_export_is_refused_as_busy_and_the_slot_comes_back():
    from src.database.session import init_db

    init_db()
    slot = export_slots.claim(export_slots.ARTICLES)
    try:

        async def run() -> list[int]:
            async with _client() as c:
                busy = await c.get("/api/articles/export", params={"format": "json"})
                assert busy.json()["detail"] == export_slots.BUSY_DETAIL
                slot.release()
                return [busy.status_code, (await c.get("/api/articles/export", params={"format": "json"})).status_code, (await c.get("/api/articles/export")).status_code]

        assert asyncio.run(run()) == [429, 200, 200]
        assert not export_slots.held(export_slots.ARTICLES)
    finally:
        slot.release()


def test_an_export_whose_reader_has_gone_is_ended_and_frees_its_slot():
    """The dependency as FastAPI drives it, with a statement that would run for minutes: the disconnect interrupts it."""
    import sqlite3

    from fastapi import HTTPException, Request

    async def run() -> int:
        gone = asyncio.Event()

        async def receive() -> dict:
            await gone.wait()
            return {"type": "http.disconnect"}

        dep = export_slots.export_reader(Request({"type": "http", "headers": []}, receive))
        reader = await dep.__anext__()
        con = sqlite3.connect(":memory:", check_same_thread=False)
        reader.reads_from(con)
        endless = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) SELECT count(*) FROM n"
        query = asyncio.create_task(anyio.to_thread.run_sync(lambda: con.execute(endless).fetchone()))
        await asyncio.sleep(0.2)
        assert not query.done()
        gone.set()
        try:
            with pytest.raises(sqlite3.OperationalError) as err:
                await asyncio.wait_for(asyncio.shield(query), _WAIT_S)
        finally:
            con.interrupt()  # a failing check must not leave the endless query running
        with pytest.raises(export_slots.ReaderGone):
            reader.check()
        with pytest.raises(HTTPException) as answer:
            await dep.athrow(err.value)
        con.close()
        return answer.value.status_code

    assert asyncio.run(run()) == 499


def _receive_that_loses_a_cancel(times: int = 1):
    """What Starlette's ``receive_or_disconnect`` does to a cancel that lands while its own scope is being cancelled: it is swallowed, and an ordinary message is returned."""
    state = {"lost": 0}

    async def receive() -> dict:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            if state["lost"] >= times:
                raise
            state["lost"] += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    return receive, state


class _Request:
    def __init__(self, receive) -> None:
        self.receive = receive


@pytest.mark.parametrize("times", [0, 1, 3])
def test_the_watch_for_a_gone_reader_ends_although_its_cancel_was_swallowed(times):
    """The macOS run: a refused export was never answered, and kept the one slot."""
    receive, state = _receive_that_loses_a_cancel(times)

    async def run():
        async def exchange():
            watched = export_slots.export_reader(_Request(receive))
            await anext(watched)
            await asyncio.sleep(0.05)
            with pytest.raises(ValueError, match="refused"):
                await watched.athrow(ValueError("refused"))

        began = time.monotonic()
        await asyncio.wait_for(exchange(), 5)
        assert time.monotonic() - began < 4, "it ended by the limit of this test only"
        return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    assert asyncio.run(run()) == [], "the watch is still running"
    assert state["lost"] == min(times, 1), "once the exchange is over it asks for no other message"


@pytest.mark.parametrize("times", [0, 1, 3])
def test_a_press_to_go_online_is_answered_although_a_cancel_was_swallowed(times):
    receive, _state = _receive_that_loses_a_cancel(times)

    async def run():
        return await asyncio.wait_for(_has_gone(_Request(receive)), 5)

    assert asyncio.run(run()) is False


async def _has_gone(request) -> bool:
    try:
        async with control_lane.while_asked(request):
            return False
    except HTTPException as exc:
        assert exc.status_code == 499
        return True


def _behind_middlewares(leaves_after: float | None, *, turn_s: float = 0.0, stall: tuple[float, float] | None = None) -> bool:
    """Whether ``while_asked`` calls the page gone under six real http middlewares, for a page that closes its connection after ``leaves_after`` seconds. ``turn_s``: how long every turn
    of the event loop takes; ``stall``: one stall, as (when it begins, how long)."""
    from starlette.applications import Starlette
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    said: list[bool] = []

    async def route(request):
        said.append(await _has_gone(request))
        return PlainTextResponse("")

    async def passes(request, call_next):
        return await call_next(request)

    small = Starlette(routes=[Route("/", route)])
    for _ in range(6):
        small.add_middleware(BaseHTTPMiddleware, dispatch=passes)
    scope = {
        "type": "http", "method": "GET", "path": "/", "raw_path": b"/", "query_string": b"", "headers": [], "scheme": "http",
        "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 1), "http_version": "1.1", "root_path": "", "asgi": {"version": "3.0"},
    }  # fmt: skip

    async def run() -> None:
        left, first = asyncio.Event(), [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive() -> dict:
            if first:
                return first.pop()
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(_message) -> None:
            pass

        async def slow() -> None:
            while turn_s:
                time.sleep(turn_s)
                await asyncio.sleep(0)

        noise = asyncio.create_task(slow())
        loop = asyncio.get_running_loop()
        if stall is not None:
            loop.call_later(stall[0], time.sleep, stall[1])
        if leaves_after is not None:
            loop.call_later(leaves_after, left.set)
        await asyncio.wait_for(small(scope, receive, send), _WAIT_S)
        noise.cancel()

    asyncio.run(run())
    return said[0]


@pytest.mark.parametrize("turn_s", [0.0, 0.0002, 0.002, 0.005])
def test_a_dropped_press_is_recognised_on_a_slow_event_loop(turn_s):
    """The message needs some turns of the loop through every middleware: on a slow one the 50 ms were over first, and the dropped press went online."""
    assert [_behind_middlewares(0.0, turn_s=turn_s) for _ in range(5)] == [True] * 5
    assert _behind_middlewares(None, turn_s=turn_s) is False


def test_a_dropped_press_is_recognised_after_a_stall_that_took_the_whole_wait():
    assert [_behind_middlewares(0.02, stall=(0.01, 0.08)) for _ in range(5)] == [True] * 5


@pytest.mark.parametrize("path", ["/api/system/network", "/api/system/egress-window", "/api/scheduler/start"])
def test_a_page_that_leaves_while_its_press_waits_for_its_turn_opens_nothing(monkeypatch, path):
    """It was looked at once, before the wait for the lane or for a shared thread; a press dropped during that wait still went online."""
    from src.ingest import egress_window
    from src.scheduler import runner

    class Scheduler:
        def start(self, gate=None) -> bool:
            return True

    monkeypatch.setattr(runner, "get_scheduler", Scheduler)
    monkeypatch.setattr("src.api.scheduler.get_scheduler", Scheduler)
    busy = threading.Event()

    async def press(leaves: bool) -> bool:
        """Whether the app went online for it."""
        busy.clear()
        ingest.activate_kill_switch()
        left, body = asyncio.Event(), [json.dumps({"online": True, "open": True}).encode()]

        async def receive() -> dict:
            if body:
                return {"type": "http.request", "body": body.pop(), "more_body": False}
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(_message) -> None:
            pass

        headers = [(b"host", b"127.0.0.1"), (b"content-type", b"application/json"), (action_token.ACTION_TOKEN_HEADER.lower().encode(), action_token.token().encode())]
        scope = {
            "type": "http", "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"", "headers": headers, "scheme": "http",
            "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 1), "http_version": "1.1", "root_path": "", "asgi": {"version": "3.0"},
        }  # fmt: skip
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens, held = 1, []
        held.append(control_lane.in_order(lambda: busy.wait(_WAIT_S)))
        held.append(asyncio.ensure_future(anyio.to_thread.run_sync(lambda: busy.wait(_WAIT_S))))
        await asyncio.sleep(0.05)
        exchange = asyncio.ensure_future(app(scope, receive, send))
        await asyncio.sleep(0.5)  # well past the first look
        assert not exchange.done(), "the press is not waiting for its turn: this proves nothing"
        if leaves:
            left.set()
            await asyncio.sleep(0.1)
        busy.set()
        await asyncio.wait_for(asyncio.gather(exchange, *held, return_exceptions=True), _WAIT_S)
        return not ingest.kill_switch_active() or bool(egress_window.status()["open"])

    try:
        assert asyncio.run(press(False)) is True
        egress_window.close_window()
        assert asyncio.run(press(True)) is False
    finally:
        busy.set()
        egress_window.close_window()
        ingest.activate_kill_switch()


def test_a_connection_that_cannot_be_read_opens_nothing():
    async def receive() -> dict:
        raise RuntimeError("Unexpected message received")

    assert asyncio.run(_has_gone(_Request(receive))) is True


def test_a_refused_export_is_answered_whatever_the_event_loop_is_doing():
    """The same through the whole app: a loop busy for a fraction of a millisecond at every turn made every one of these hang."""

    async def run():
        async def busy():
            while True:
                time.sleep(0.0002)
                await asyncio.sleep(0)

        noise = asyncio.create_task(busy())
        try:
            async with _client() as c:
                for _ in range(15):
                    answer = await asyncio.wait_for(c.get("/api/articles/export", params={"format": "xml"}), _WAIT_S)
                    assert answer.status_code == 400, answer.text
        finally:
            noise.cancel()

    asyncio.run(run())
    assert not export_slots.held(export_slots.ARTICLES)


def test_an_error_of_the_route_itself_is_not_hidden_while_the_reader_is_there():
    from fastapi import Request

    async def run() -> None:
        async def receive() -> dict:
            await asyncio.Event().wait()
            return {}

        dep = export_slots.export_reader(Request({"type": "http", "headers": []}, receive))
        reader = await dep.__anext__()
        reader.check()
        with pytest.raises(ValueError, match="its own"):
            await dep.athrow(ValueError("its own"))

    asyncio.run(run())


# -- the page ---------------------------------------------------------------------------------------------------------


def test_the_page_keeps_a_connection_free_for_a_control():
    out = subprocess.run(["node", str(_ROOT / "tests" / "oo_make_room_node_test.js")], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "15 groups passed" in out.stdout


def test_both_pages_say_the_app_stayed_offline_after_a_wipe_that_did_not_end_clean():
    line = "Offline — every new network request is refused. One in-flight request may finish."
    unlock = (_ROOT / "src/static/unlock.js").read_text(encoding="utf-8")
    page = (_ROOT / "src/static/app-backup.js").read_text(encoding="utf-8")
    assert unlock.count(line) == 2 and page.count(line) == 2


def test_another_sites_page_cannot_hold_the_one_export_slot():
    async def run() -> httpx.Response:
        async with _client() as c:
            return await c.get("/api/articles/export", headers={"Origin": "", "Sec-Fetch-Site": "cross-site"})

    assert asyncio.run(run()).status_code == 403
    assert not export_slots.held(export_slots.ARTICLES)


@pytest.mark.skipif(shutil.which("node") is None, reason="node")
def test_a_collection_button_that_says_on_turns_off_without_asking_first():
    body = "async " + function_source((_ROOT / "src" / "static" / "app-sources.js").read_text(encoding="utf-8"), "collectToggle").removeprefix("async ")
    script = """
const did = [];
let state = "on";
const $ = () => ({ getAttribute: () => state });
const api = async (p) => { did.push(p); return { running: false }; };
const schedulerStop = async () => did.push("stop"), schedulerStart = async () => did.push("start"), loadScheduler = () => {};
""" + body + """
(async () => { await collectToggle(); state = "off"; await collectToggle(); console.log(did.join(" ")); })();
"""
    out = subprocess.run(["node", node_file(script)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.stdout.strip() == "stop /api/scheduler/status start", out.stderr


def test_a_changed_fetch_mode_is_no_press_to_go_offline():
    """Row 1349's refusals move the same count: one between the request and the opening does not close the AI-install window, a press does."""
    from src import ingest

    epoch = ingest.kill_switch_epoch()
    ingest.note_transport_refusal()
    assert ingest.kill_switch_epoch() != epoch and not ingest.switch_engaged_after(epoch)
    ingest.engage_kill_switch()
    assert ingest.switch_engaged_after(epoch)


def test_opening_the_ai_install_window_survives_a_changed_fetch_mode(monkeypatch):
    import contextvars

    from src import ingest
    from src.api import system
    from src.ingest import egress_window as ew

    closed = []
    monkeypatch.setattr(ew, "close_window", lambda: closed.append(True))
    monkeypatch.setattr(ew, "collector_running", lambda: False)

    def ask() -> dict:
        ingest.note_request_arrival()
        return system.set_egress_window(system.EgressWindowBody(open=True))

    # In a context of its own, as each request has: the arrival noted here must not reach the next test on this thread.
    monkeypatch.setattr(ew, "open_window", lambda *_a, **_k: ingest.note_transport_refusal() or {"open": True})
    assert contextvars.copy_context().run(ask)["open"] is True
    assert closed == [], "a refusal over the fetch mode is not a press to go offline"
    monkeypatch.setattr(ew, "open_window", lambda *_a, **_k: ingest.engage_kill_switch() or {"open": True})
    contextvars.copy_context().run(ask)
    assert closed == [True]
