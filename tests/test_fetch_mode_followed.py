"""A fetcher follows the fetch mode it was built under (row 1349).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A recording adapter stands where the socket would be, so nothing here opens one.
"""

from __future__ import annotations

import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from requests.adapters import BaseAdapter

import src.ingest as ingest
import src.safety.transport_watch as tw
from src.ingest import (
    EthicalFetcher,
    TransportChanged,
    kill_switch_engaged_since,
    kill_switch_epoch,
    transport_stopped,
)
from src.ingest.fetch_verdict import TRANSPORT_CHANGE_REFUSAL, classify_fetch_failure
from src.safety import fetcher as fetcher_mod
from src.safety.fetcher import following_fetcher, make_fetcher
from tests.locale_forms import load_locale

_LOCALES = Path(__file__).resolve().parent.parent / "src" / "static" / "locales"
_URL = "https://news.example.org/a"


class _Recorder(BaseAdapter):
    def __init__(self, on_chunk=None) -> None:
        super().__init__()
        self.feed = b""
        self.sent: list[str] = []
        self.on_chunk = on_chunk

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        self.sent.append(request.url)
        resp = requests.models.Response()
        resp.status_code = 200
        resp.url, resp.request, resp.encoding = request.url, request, "utf-8"
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        robots = request.url.endswith("/robots.txt")
        feed = self.feed if request.url.endswith("/rss") else b""
        if feed:
            resp.headers["Content-Type"] = "application/rss+xml"
        on_chunk = None if robots else self.on_chunk

        class _Raw:
            def stream(self, *_a, **_k):
                if feed:
                    yield feed
                    return
                for i in range(4):
                    if on_chunk:
                        on_chunk(i)
                    yield b"\n" if robots else b"<p>text</p>"

            def close(self):
                pass

            def release_conn(self):
                pass

        resp.raw = _Raw()
        return resp

    def close(self) -> None:
        pass


@pytest.fixture()
def mode(monkeypatch, tmp_path):
    """Set the fetch mode the way a save does: the value, then the bump every save makes."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    for name in ("OO_FETCH_MODE", "OO_HTTP_PROXY", "OO_HTTP_PROXIES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(fetcher_mod, "_FOLLOWING", {})
    monkeypatch.setattr(EthicalFetcher, "_guard_target", lambda self, host: self.refuse_changed_transport())

    def _set(name: str) -> None:
        monkeypatch.setenv("OO_FETCH_MODE", name)
        monkeypatch.setenv("OO_HTTP_PROXY", "socks5h://127.0.0.1:9050")
        tw.bump()

    return _set


def _fetcher(on_chunk=None):
    f = make_fetcher(min_interval_s=0.0, retry_backoff_s=0.0)
    rec = _Recorder(on_chunk)
    f.session.mount("https://", rec)
    f.session.mount("http://", rec)
    return f, rec


def test_a_fetcher_sends_while_the_mode_it_was_built_under_stays(mode):
    f, rec = _fetcher()
    f._guarded_redirect_get(_URL)
    assert rec.sent == [_URL] and not transport_stopped(f)


def test_a_fetcher_sends_nothing_after_the_mode_changed(mode):
    f, rec = _fetcher()
    epoch = kill_switch_epoch()
    mode("protected")
    for call in (lambda: f.fetch(_URL), lambda: f._guarded_redirect_get(_URL), lambda: f._guard_target("news.example.org")):
        with pytest.raises(TransportChanged):
            call()
    assert rec.sent == [] and transport_stopped(f)
    # Not the target's failure, and not the Stop button: recorders store nothing, screens name the cause.
    assert kill_switch_engaged_since(epoch) and ingest.stopped_by_field(epoch) == {"fetch_mode_changed": True}
    assert classify_fetch_failure(TRANSPORT_CHANGE_REFUSAL) == "offline"


def test_the_body_stops_at_the_next_chunk(mode):
    seen: list[int] = []

    def on_chunk(i: int) -> None:
        seen.append(i)
        if i == 1:
            mode("protected")

    f, _rec = _fetcher(on_chunk)
    with pytest.raises(TransportChanged):
        f.fetch(_URL)
    assert seen == [0, 1]


def test_the_next_fetcher_is_built_under_the_new_mode(mode):
    first = following_fetcher("t1349")
    mode("protected")
    second = following_fetcher("t1349")
    assert second is not first and transport_stopped(first) and not transport_stopped(second)


def test_a_press_of_stop_is_not_named_a_mode_change(mode):
    epoch = kill_switch_epoch()
    ingest.activate_kill_switch()
    try:
        assert kill_switch_engaged_since(epoch) and ingest.stopped_by_field(epoch) == {}
    finally:
        ingest.clear_kill_switch()


def test_a_mode_change_does_not_keep_a_start_from_clearing_the_switch(mode):
    ingest.activate_kill_switch()
    try:
        epoch = kill_switch_epoch()
        ingest.note_transport_refusal()
        assert ingest.clear_kill_switch_unless_engaged_since(epoch)
    finally:
        ingest.clear_kill_switch()


# ------------------------------------------------------------------- every thread, at once


def test_a_save_reaches_a_running_fetcher_at_once(mode):
    """Through the real save, with the usual interval between two readings of the settings still running."""
    from src.safety.settings import save_settings

    f, rec = _fetcher()
    f._guarded_redirect_get(_URL)
    save_settings({"fetch_mode": "protected", "http_proxy": "socks5h://127.0.0.1:9050"})
    with pytest.raises(TransportChanged):
        f._guarded_redirect_get(_URL)
    assert rec.sent == [_URL]


def test_no_thread_goes_on_while_another_reads_the_settings(mode, monkeypatch):
    f, rec = _fetcher()
    f._guarded_redirect_get(_URL)
    mode("protected")
    reading, go = threading.Event(), threading.Event()
    real = tw._id_now

    def slow() -> str:
        if threading.current_thread().name == "first":
            reading.set()
            go.wait(30)
        return real()

    monkeypatch.setattr(tw, "_id_now", slow)
    first = threading.Thread(target=lambda: transport_stopped(f), name="first")
    first.start()
    try:
        assert reading.wait(30)
        with pytest.raises(TransportChanged):
            f._guarded_redirect_get(_URL)
    finally:
        go.set()
        first.join(30)
    assert rec.sent == [_URL]


def test_another_jobs_refusal_is_not_this_jobs(mode):
    epoch = kill_switch_epoch()
    other = threading.Thread(target=ingest.note_transport_refusal)
    other.start()
    other.join(30)
    assert not kill_switch_engaged_since(epoch) and ingest.stopped_by_field(epoch) == {}


def test_the_check_comes_before_the_name_lookup(monkeypatch, tmp_path):
    from src.ingest import airplane

    airplane.ensure_connect_guard_installed()
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_FETCH_MODE", "transparent")
    f, rec = _fetcher()
    asked: list[object] = []
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: asked.append(a) or [])
    monkeypatch.setenv("OO_FETCH_MODE", "protected")
    monkeypatch.setenv("OO_HTTP_PROXY", "socks5h://127.0.0.1:9050")
    tw.bump()
    for call in (lambda: f._guard_target("news.example.org"), lambda: f.fetch(_URL), lambda: f.declared_sitemaps(_URL)):
        with pytest.raises(TransportChanged):
            call()
    assert asked == [] and rec.sent == []


def test_a_fetcher_kept_for_long_refuses_while_the_settings_cannot_be_read(mode, monkeypatch):
    import src.safety.settings as settings
    from src.config.kv_store import KvReadError

    monkeypatch.setattr(tw, "RECHECK_S", 0.0)
    first = following_fetcher("t1349b")
    real = settings._read_raw

    def locked():
        raise KvReadError("locked")

    monkeypatch.setattr(settings, "_read_raw", locked)
    held = following_fetcher("t1349b")
    with pytest.raises((TransportChanged, fetcher_mod.TransportUnavailable)):
        held.fetch(_URL)
    monkeypatch.setattr(settings, "_read_raw", real)
    again = following_fetcher("t1349b")
    assert not transport_stopped(again) and (again is not first or not transport_stopped(first))


# ------------------------------------------------------------------- the jobs


def test_a_robots_read_cut_by_the_change_is_not_kept(mode, monkeypatch):
    f, rec = _fetcher()
    mode("protected")
    with pytest.raises(TransportChanged):
        f._get_robots("https://news.example.org", "news.example.org")
    assert rec.sent == [] and f.cache_stats().get("robots_hosts", 0) == 0


def test_a_pass_defers_the_sources_left(mode):
    from src.scheduler.runner import _PassWindDown

    f, _rec = _fetcher()
    wind = _PassWindDown(budget_s=0.0, max_sources=0, fetcher=f)
    assert wind.admit() is None
    mode("protected")
    assert wind.admit() == "transport"


def test_a_lane_pauses_before_its_next_kind(mode, monkeypatch):
    from src.scheduler import runner
    from src.scheduler.settings import SchedulerSettings

    f, _rec = _fetcher()
    ran: list[str] = []

    def step(kind):
        def _run(*_a, **_k):
            ran.append(kind)
            mode("protected")
            return {}

        return _run

    monkeypatch.setattr(runner, "_LANE_STEPS", {k: step(k) for k in runner._LANE_STEPS})
    out = runner.run_housekeeping_lane(_NoDb(), f, SchedulerSettings())
    assert len(ran) == 1 and out["_paused"]["reason"] == "fetch_mode_changed" and out["_paused"]["remaining"]


def _engine():
    from src.database.models import Base
    from tests._app_engine import app_sqlite_engine

    eng = app_sqlite_engine()
    Base.metadata.create_all(eng)
    return eng


class _NoDb:
    def __getattr__(self, name):
        return lambda *a, **k: None


def test_a_feed_stops_between_entries_and_says_which_stop(mode):
    from sqlalchemy.orm import Session

    from src.database.models import FeedFetchState, Source
    from src.ingest.pipeline import ingest_source

    pages: list[int] = []

    def on_chunk(i: int) -> None:
        if i == 0:
            pages.append(1)
            mode("protected")

    f, rec = _fetcher(on_chunk)
    items = "".join(f"<item><title>a{i}</title><link>https://news.example.org/a{i}</link></item>" for i in range(3))
    rec.feed = f'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>{items}</channel></rss>'.encode()
    with Session(_engine()) as db:
        source = Source(name="s", domain="news.example.org", rss_url="https://news.example.org/rss", enabled=True, language="en")
        db.add(source)
        db.commit()
        tally = ingest_source(db, source, fetcher=f)
        assert all(st.skip_until is None for st in db.query(FeedFetchState).all())
    assert len(pages) == 1 and tally["stopped_unwalked"] == 2 and tally["fetch_mode_changed"] == 1, tally


def test_a_law_document_is_left_as_it_was(mode, monkeypatch):
    from sqlalchemy.orm import Session

    from src.database.models import LawDocument
    from src.law.track import track_document

    f, rec = _fetcher()
    with Session(_engine()) as db:
        doc = LawDocument(jurisdiction="de", title="Act", url="https://law.example.org/a", last_status="unchanged")
        db.add(doc)
        db.commit()
        mode("protected")
        out = track_document(db, f, doc)
        assert doc.last_status == "unchanged" and doc.last_checked_at is None
    assert out["offline"] is True and out["fetch_mode_changed"] is True and rec.sent == []


def test_a_source_check_that_stopped_says_so_and_files_nothing(mode, monkeypatch, tmp_path):
    from src.monitoring import preflight

    f, rec = _fetcher()
    mode("protected")
    from sqlalchemy.orm import Session

    from src.database.models import Source, SourceMetadata

    with Session(_engine()) as db:
        db.add_all([Source(name=f"s{i}", domain=f"s{i}.example.org", enabled=True) for i in range(3)])
        db.commit()
        out = preflight.preflight_sources(db, f)
        assert db.query(SourceMetadata).count() == 0
    assert out["stopped"] == preflight.MODE_CHANGED_STOP and out["complete"] is False
    assert not preflight.has_run_before() and rec.sent == []


def test_a_statistics_refresh_names_the_change(mode, monkeypatch):
    from src.stats import fetch as statfetch
    from src.stats import subscriptions

    db = SimpleNamespace(rollback=lambda: None, flush=lambda: None, commit=lambda: None)
    due = [SimpleNamespace(source="worldbank", indicator="X", country="all", last_fetched_at=None, last_status=None) for _ in range(3)]
    monkeypatch.setattr(subscriptions, "due_subscriptions", lambda *a, **k: due)

    def refused(*_a, **_k):
        ingest.note_transport_refusal()
        raise tw.TransportStopped("protected")

    monkeypatch.setattr(statfetch, "fetch_worldbank", refused)
    out = subscriptions.refresh_due(db, get=lambda *a, **k: None)
    assert out["skipped_offline"] == 3 and out["fetch_mode_changed"] is True and out["errors"] == 0
    assert all(s.last_status is None for s in due)


def test_a_health_check_does_not_call_the_sources_down(mode, monkeypatch):
    from sqlalchemy.orm import Session

    from src.api import monitoring
    from src.database.models import Source

    f, _rec = _fetcher()
    mode("protected")
    with Session(_engine()) as db:
        db.add_all([Source(name=f"s{i}", domain=f"s{i}.example.org", enabled=True, rss_url=f"https://s{i}.example.org/rss") for i in range(3)])
        db.commit()
        got = monitoring.sources_health(limit=10, db=db, fetcher=f)
    assert got["summary"] == {"refused_by_fetch_mode_change": 3}


def test_a_source_search_by_country_pauses_and_says_why(mode, monkeypatch, tmp_path):
    from contextlib import nullcontext

    from src.catalog import discover_job

    def refused(*_a, **_k):
        ingest.note_transport_refusal()
        raise tw.TransportStopped("protected")

    monkeypatch.setattr(discover_job, "discover_sources", refused, raising=False)
    monkeypatch.setattr("src.catalog.discover.discover_sources", refused)
    out = discover_job.run_world_discovery(
        SimpleNamespace(stopping=False, set_progress=lambda **_k: None), countries=["FR", "DE"], run_query=lambda *a, **k: [],
        session_factory=lambda: nullcontext(None), state_path=tmp_path / "state.json", sleep_s=0.0)
    assert out["countries_done"] == 0 and out["errors"] == []
    assert out["paused_reason"] == out["paused_reason_i18n"] == "the fetch mode changed or could not be read — progress is saved, start again to resume"


def test_every_language_has_the_words():
    keys = (
        "The fetch mode was changed, or the safety settings could not be read, so this stopped before its end. Start it again to "
        "fetch under the settings now in force.",
        "{n} not fetched (the fetch mode changed or could not be read)",
        "Not fetched (the fetch mode changed or could not be read)",
        "The last pass stopped before its end because the fetch mode was changed or the safety settings could not be read. The "
        "sources it had left go first in the next pass.",
        "the fetch mode changed or could not be read — progress is saved, start again to resume",
    )
    files = sorted(_LOCALES.glob("*.json"))
    assert len(files) == 12
    for path in files:
        data = load_locale(path)
        for key in keys:
            assert data.get(key, "").strip() and ("{n}" in key) == ("{n}" in data[key]), (path.name, key)
