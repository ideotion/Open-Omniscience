"""Row 1355: a page body is read for a limited time in all, whatever the server does with it, and a Stop ends the read."""

from __future__ import annotations

import gzip
import os
import threading
import time

import pytest
import requests

import src.ingest as ingest
from src.ingest import EthicalFetcher, FetchFailed
from tests.test_robots_read_bounds_row1407 import _http, site  # noqa: F401 - the loopback server


def _drip(length: bool):
    head = {"Content_Type": "text/html", "Content_Length": "100000" if length else None}
    yield _http(**head)
    for _ in range(100):
        time.sleep(0.1)
        yield b"x"


def _silent():
    yield _http(Content_Type="text/html", Content_Length="100")
    time.sleep(3)
    yield b"x" * 100


def _fetch(site, page, **limits):  # noqa: F811
    served, fetcher = site(lambda path: _http(status="404 Not Found") if path == "/robots.txt" else page())
    for name, value in limits.items():
        setattr(fetcher, name, value)
    return served, fetcher


@pytest.mark.parametrize("length", [True, False])
def test_a_body_sent_a_byte_at_a_time_ends_at_the_limit(site, length):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _drip(length), body_deadline_s=1.0)
    started = time.monotonic()
    with pytest.raises(FetchFailed, match="slow or trickling"):
        fetcher.fetch(served.base + "/page")
    assert time.monotonic() - started < 5


def test_a_stop_ends_the_read(site):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _drip(True))
    timer = threading.Timer(0.7, ingest.activate_kill_switch)
    timer.start()
    started = time.monotonic()
    with pytest.raises(FetchFailed) as caught:
        fetcher.fetch(served.base + "/page")
    timer.join()
    assert time.monotonic() - started < 5 and str(caught.value) == ingest.KILL_SWITCH_REFUSAL


@pytest.mark.parametrize("which", ["page", "robots.txt"])
def test_a_stop_pressed_just_before_the_read_and_cleared_during_it_is_seen(site, monkeypatch, which):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _http(b"<p>hello", Content_Type="text/html"))
    if which == "robots.txt":
        served.answer = lambda path: _http(b"User-agent: *\nAllow: /\n")
    held, owner, name = ingest._held_to_time, *((fetcher, "_read_body") if which == "page" else (ingest, "_read_within"))
    read = getattr(owner, name)

    def pressed(*args, **kwargs):
        if served.asked[-1] == f"/{which}":
            ingest.activate_kill_switch()
        return read(*args, **kwargs)

    def cleared(*args):
        ingest.clear_kill_switch()
        return held(*args)

    monkeypatch.setattr(owner, name, pressed)
    monkeypatch.setattr(ingest, "_held_to_time", cleared)
    with pytest.raises(FetchFailed) as caught:
        fetcher.fetch(served.base + "/page")
    assert str(caught.value) == ingest.KILL_SWITCH_REFUSAL


def test_a_body_cut_short_by_the_server_is_a_failure_as_before(site):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _http(b"<p>half", Content_Type="text/html", Content_Length="5000"))
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        fetcher.fetch(served.base + "/page")


@pytest.mark.parametrize("encoding", ["gzip, gzip", "gzip,deflate"])
def test_a_body_compressed_more_than_once_is_not_read(site, encoding):  # noqa: F811
    body = gzip.compress(gzip.compress(b"") * 100_000)
    served, fetcher = _fetch(site, lambda: _http(body, Content_Type="text/html", Content_Encoding=encoding))
    with pytest.raises(FetchFailed, match="compressed more than once"):
        fetcher.fetch(served.base + "/page")


@pytest.mark.parametrize("encoding", ["identity, identity", "aws-chunked,", "none"])
def test_a_label_that_names_no_compression_is_no_matter(site, encoding):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _http(b"<p>hello", Content_Type="text/html", Content_Encoding=encoding))
    assert fetcher.fetch(served.base + "/page").content == "<p>hello"


def test_a_changed_mode_ends_the_read_under_its_own_name(site, monkeypatch):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _silent())
    changed = threading.Event()

    class _Watch:
        def stop_reason(self):
            return "changed" if changed.is_set() else None

    def refuse():
        if changed.is_set():
            raise ingest.TransportChanged("the fetch mode changed")

    monkeypatch.setattr(fetcher, "_transport_watches", lambda: [_Watch()])
    monkeypatch.setattr(fetcher, "refuse_changed_transport", refuse)
    timer = threading.Timer(0.7, changed.set)
    timer.start()
    started = time.monotonic()
    with pytest.raises(ingest.TransportChanged):
        fetcher.fetch(served.base + "/page")
    assert time.monotonic() - started < (2.5 if os.name != "nt" else 8)  # Windows: shutting a connection wakes no read of a silent host
    timer.join()


def test_an_ordinary_page_is_read_as_before(site):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _http(gzip.compress(b"<p>hello"), Content_Type="text/html", Content_Encoding="gzip"))
    assert fetcher.fetch(served.base + "/page").content == "<p>hello"


def test_no_reading_thread_is_left(site):  # noqa: F811
    served, fetcher = _fetch(site, lambda: _http(b"<p>hello", Content_Type="text/html"))
    fetcher.fetch(served.base + "/page")
    deadline = time.monotonic() + 3
    while any(t.name == "oo-read-limit" for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not any(t.name == "oo-read-limit" for t in threading.enumerate())
    assert isinstance(fetcher, EthicalFetcher)
