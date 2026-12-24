"""A fetcher follows the fetch mode it was built under (row 1349).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A recording adapter stands where the socket would be, so nothing here opens one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import requests
from requests.adapters import BaseAdapter

import src.ingest as ingest
import src.safety.transport_watch as tw
from src.ingest import EthicalFetcher, TransportChanged, kill_switch_engaged_since, kill_switch_epoch, transport_stopped
from src.ingest.fetch_verdict import TRANSPORT_CHANGE_REFUSAL, classify_fetch_failure
from src.safety import fetcher as fetcher_mod
from src.safety.fetcher import following_fetcher, make_fetcher
from tests.locale_forms import load_locale

_LOCALES = Path(__file__).resolve().parent.parent / "src" / "static" / "locales"
_URL = "https://news.example.org/a"


class _Recorder(BaseAdapter):
    def __init__(self, on_chunk=None) -> None:
        super().__init__()
        self.sent: list[str] = []
        self.on_chunk = on_chunk

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        self.sent.append(request.url)
        resp = requests.models.Response()
        resp.status_code = 200
        resp.url, resp.request, resp.encoding = request.url, request, "utf-8"
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        robots = request.url.endswith("/robots.txt")
        on_chunk = None if robots else self.on_chunk

        class _Raw:
            def stream(self, *_a, **_k):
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


def test_every_language_has_the_words():
    keys = (
        "The fetch mode was changed, or the safety settings could not be read, so this stopped before its end. Start it again to "
        "fetch under the settings now in force.",
        "{n} not fetched (the fetch mode was changed)",
        "Not fetched (the fetch mode was changed)",
        "The last pass stopped before its end because the fetch mode was changed or the safety settings could not be read. The "
        "sources it had left go first in the next pass.",
        "the fetch mode was changed — progress is saved, start again to resume",
    )
    files = sorted(_LOCALES.glob("*.json"))
    assert len(files) == 12
    for path in files:
        data = load_locale(path)
        for key in keys:
            assert data.get(key, "").strip() and ("{n}" in key) == ("{n}" in data[key]), (path.name, key)
