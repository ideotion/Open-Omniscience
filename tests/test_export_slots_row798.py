"""Row 798: one diagnostics export of each kind at a time; a stalled, gone or failed one lets go of its slot.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

About twelve stalled downloads of the source-quality or keyword export from a local page took the small profile's
whole pool (6 + 6), and every other route then waited out the pool's 30 s time-out. Each test drives the real
application (every middleware in front of the route); the exports' work is replaced by a stand-in that holds a
connection of the test's own engine for as long as the test says, so nothing here reads a corpus.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from src.analytics import source_quality as sq
from src.api import export_slots
from src.api.diagnostics import keywords as kw_route
from src.api.export_slots import KEYWORDS, SOURCE_QUALITY, held
from src.api.heavy import BUSY_DETAIL
from src.api.main import app
from src.api.ratelimit import limiter
from src.database.models import Base
from src.database.session import get_db
from tests._app_engine import app_sqlite_engine

SQ_URL = "/api/diagnostics/source-quality?download=1&seed=7"
KW_URL = "/api/diagnostics/keywords"
WAIT_S = 20.0


@pytest.fixture()
def store(tmp_path):
    """An engine sized as the small profile's pool (6 + 6), a short pool wait, and the app's sessions bound to it."""
    engine = app_sqlite_engine(
        tmp_path / "s.db", poolclass=QueuePool, pool_size=6, max_overflow=6, pool_timeout=2,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, future=True)
    opened = {"n": 0}

    def _db():
        opened["n"] += 1
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    export_slots._reset_for_tests()
    limiter.reset()
    app.dependency_overrides[get_db] = _db
    try:
        yield engine, opened
    finally:
        app.dependency_overrides.pop(get_db, None)
        limiter.reset()
        export_slots._reset_for_tests()
        engine.dispose()


class _Gate:
    """A stand-in export: takes a connection, says it has started, then waits for ``go`` (or a short default)."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.go = threading.Event()
        self.runs = 0

    def hold(self, db) -> None:  # noqa: ANN001
        db.execute(text("SELECT 1"))  # a pool connection is checked out from here until the session closes
        self.runs += 1
        self.started.set()
        assert self.go.wait(WAIT_S), "the test never let the export go"


@pytest.fixture()
def sq_gate(monkeypatch):
    gate = _Gate()

    def fake_zip(db, **_kw):  # noqa: ANN001
        gate.hold(db)
        yield b"PK-stand-in"

    monkeypatch.setattr(sq, "iter_quality_report_zip", fake_zip)
    return gate


@pytest.fixture()
def kw_gate(monkeypatch):
    gate = _Gate()

    def fake_maps(db, _check):  # noqa: ANN001
        gate.hold(db)
        raise HTTPException(status_code=503, detail="stand-in ends here")

    monkeypatch.setattr(kw_route, "ArticleMaps", fake_maps)
    return gate


def _client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def _in_thread(url: str) -> tuple[threading.Thread, dict]:
    got: dict = {}

    def run() -> None:
        got["resp"] = _client().get(url)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, got


def _wait_until(cond, seconds: float = WAIT_S) -> bool:  # noqa: ANN001
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_one_export_of_each_kind_runs_and_the_next_of_a_kind_is_refused(store, sq_gate, kw_gate):
    t_sq, got_sq = _in_thread(SQ_URL)
    t_kw, got_kw = _in_thread(KW_URL)
    assert sq_gate.started.wait(WAIT_S) and kw_gate.started.wait(WAIT_S), "one of each kind must be let in"
    assert held(SOURCE_QUALITY) and held(KEYWORDS)

    for url in (SQ_URL, KW_URL, KW_URL + "?format=parts"):
        refused = _client().get(url)
        assert refused.status_code == 429, url
        assert refused.json()["detail"] == BUSY_DETAIL  # the existing sentence, no new one
        # Nothing of either kind has been measured in this process yet: no figure rather than a guess.
        assert "retry-after" not in {k.lower() for k in refused.headers}
    assert sq_gate.runs == 1 and kw_gate.runs == 1, "a refused request must start no work"

    sq_gate.go.set()
    kw_gate.go.set()
    t_sq.join(WAIT_S)
    t_kw.join(WAIT_S)
    assert got_sq["resp"].status_code == 200 and got_sq["resp"].content == b"PK-stand-in"
    assert got_kw["resp"].status_code == 503
    assert not held(SOURCE_QUALITY) and not held(KEYWORDS)
    assert _client().get(SQ_URL).status_code == 200  # the slot is free again


def test_a_refusal_after_a_measured_export_says_how_long_the_last_one_took_less_what_has_run(store, sq_gate):
    sq_gate.go.set()
    first = _client().get(SQ_URL)
    assert first.status_code == 200 and not held(SOURCE_QUALITY)
    export_slots._LAST_RUN_S[SOURCE_QUALITY] = 600.0  # the last whole export took ten minutes (set: the stand-in is instant)

    sq_gate.go.clear()
    sq_gate.started.clear()
    t, got = _in_thread(SQ_URL)
    assert sq_gate.started.wait(WAIT_S)
    refused = _client().get(SQ_URL)
    assert refused.status_code == 429
    seconds = int(refused.headers["retry-after"])
    assert 590 <= seconds <= 600
    sq_gate.go.set()
    t.join(WAIT_S)
    assert got["resp"].status_code == 200 and not held(SOURCE_QUALITY)


def test_twelve_stalled_exports_take_one_connection_and_the_pool_keeps_serving(store, sq_gate, kw_gate):
    """The field's case: about twelve downloads at once on the small profile. One of each kind runs, the rest are
    refused before they open a session, and another reader still gets a connection at once."""
    engine, opened = store
    threads = [_in_thread(SQ_URL if i % 2 else KW_URL) for i in range(12)]
    assert sq_gate.started.wait(WAIT_S) and kw_gate.started.wait(WAIT_S)
    assert _wait_until(lambda: sum("resp" in got for _t, got in threads) == 10), (
        "every request beyond one of each kind is answered at once"
    )
    assert sorted(got["resp"].status_code for _t, got in threads if "resp" in got) == [429] * 10
    assert opened["n"] == 2, "a refused request must never open a session"
    assert engine.pool.checkedout() == 2
    started = time.monotonic()
    with engine.connect() as conn:  # another route's reader: not left to wait out the pool's time-out
        assert conn.execute(text("SELECT 1")).scalar() == 1
    assert time.monotonic() - started < 1.0
    sq_gate.go.set()
    kw_gate.go.set()
    assert _wait_until(lambda: not held(SOURCE_QUALITY) and not held(KEYWORDS))
    assert _wait_until(lambda: engine.pool.checkedout() == 0)
    for t, _got in threads:
        t.join(WAIT_S)


def test_an_exception_frees_the_slot(store, monkeypatch):
    def broken_zip(db, **_kw):  # noqa: ANN001
        raise RuntimeError("stand-in failure before the first piece")
        yield b""  # pragma: no cover - a generator

    monkeypatch.setattr(sq, "iter_quality_report_zip", broken_zip)
    _client().get(SQ_URL)
    assert not held(SOURCE_QUALITY)

    import src.paths

    def no_tag() -> str:
        raise RuntimeError("stand-in failure before the answer is made")

    monkeypatch.setattr(src.paths, "instance_tag", no_tag)
    assert _client().get(SQ_URL).status_code == 500
    assert not held(SOURCE_QUALITY)

    def broken_maps(db, _check):  # noqa: ANN001
        raise RuntimeError("stand-in failure inside the keyword scan")

    monkeypatch.setattr(kw_route, "ArticleMaps", broken_maps)
    assert _client().get(KW_URL).status_code == 500
    assert not held(KEYWORDS)
    assert export_slots._LAST_RUN_S == {}, "a failed export is not a measurement"


def test_an_exception_after_the_first_piece_frees_the_slot(store, monkeypatch):
    def half_zip(db, **_kw):  # noqa: ANN001
        yield b"PK-first-piece"
        raise RuntimeError("stand-in failure after the first piece")

    monkeypatch.setattr(sq, "iter_quality_report_zip", half_zip)
    _client().get(SQ_URL)
    assert _wait_until(lambda: not held(SOURCE_QUALITY))


def _asgi_get(path: str, query: str) -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "", "query_string": query.encode(),
        "headers": [(b"host", b"127.0.0.1:8000")], "client": ("127.0.0.1", 50123), "server": ("127.0.0.1", 8000),
    }


def test_a_reader_that_stops_reading_lets_go_of_the_slot(store, monkeypatch):
    """The reader keeps the connection open and reads nothing: the server's send waits for room in the socket for ever.
    Through the whole application (as uvicorn drives it, ASGI 2.3), the stalled send ends the export and frees the
    slot and the session, while the reader is still connected."""
    engine, _opened = store
    monkeypatch.setenv("OO_EXPORT_STALL_S", "0.3")
    pieces = {"made": 0}

    def endless_zip(db, **_kw):  # noqa: ANN001
        db.execute(text("SELECT 1"))
        while True:
            pieces["made"] += 1
            yield b"x" * 65536

    monkeypatch.setattr(sq, "iter_quality_report_zip", endless_zip)

    async def go() -> tuple[bool, bool]:
        connected = asyncio.Event()  # never set: the reader never leaves
        first = {"n": 0}

        async def receive() -> dict:
            if first["n"] == 0:
                first["n"] += 1
                return {"type": "http.request", "body": b"", "more_body": False}
            await connected.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body" and message.get("body"):
                await connected.wait()  # no room in the socket: the reader reads nothing

        task = asyncio.create_task(app(_asgi_get("/api/diagnostics/source-quality", "download=1&seed=7"), receive, send))
        took = False
        for _ in range(int(WAIT_S / 0.05)):
            await asyncio.sleep(0.05)
            took = took or held(SOURCE_QUALITY)
            if took and not held(SOURCE_QUALITY):
                break
        freed = took and not held(SOURCE_QUALITY)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):  # only the slot's fate is under test
            await task
        return took, freed

    took, freed = asyncio.run(go())
    assert took, "the export never started"
    assert freed, "a stalled reader kept the export's slot"
    assert pieces["made"] < 50, "the export kept making pieces for a reader that reads nothing"
    assert _wait_until(lambda: engine.pool.checkedout() == 0)


def test_a_slot_is_freed_once_however_many_paths_release_it():
    export_slots._reset_for_tests()
    slot = export_slots.claim(KEYWORDS)
    let_go = slot.hold()
    slot.release()
    slot.release()
    assert held(KEYWORDS), "the maker's hold keeps it"
    let_go()
    let_go()
    assert not held(KEYWORDS)
    again = export_slots.claim(KEYWORDS)
    let_go()  # a stale release of the earlier claim must not free the new one
    assert held(KEYWORDS)
    again.release()
    assert not held(KEYWORDS)


def test_the_keyword_answers_end_when_the_reader_stops_reading(tmp_path, monkeypatch):
    """The keyword export's two streamed forms (the JSON stream and the archive file) end on a stall like the zip, and
    the archive's scratch file goes with it."""
    monkeypatch.setenv("OO_EXPORT_STALL_S", "0.2")
    made = {"n": 0}

    def endless():
        while True:
            made["n"] += 1
            yield b"{}" * 4096

    scratch = tmp_path / "oo-keyword-scratch.zip"
    scratch.write_bytes(b"z" * (1 << 20))
    answers = [
        kw_route._ExportStream(endless(), media_type="application/json"),
        kw_route._ScratchFileResponse(str(scratch), media_type="application/zip", filename="k.zip"),
    ]

    async def drive(resp) -> None:  # noqa: ANN001
        never = asyncio.Event()

        async def receive() -> dict:
            await never.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body" and message.get("body"):
                await never.wait()

        scope = _asgi_get("/x", "")
        await asyncio.wait_for(resp(scope, receive, send), timeout=WAIT_S)

    for resp in answers:
        asyncio.run(drive(resp))  # returns: the stall ended it (a wait_for timeout here would fail the test)
    assert made["n"] < 50
    assert not scratch.exists()
