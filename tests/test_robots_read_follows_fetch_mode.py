"""Rows 1349 and 1407 together: a robots.txt read, which reads below ``iter_content``, ends when the fetch mode changes during it."""

from __future__ import annotations

import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest

import src.ingest as ingest
import src.safety.transport_watch as tw
from src.ingest import EthicalFetcher, TransportChanged, transport_stopped
from src.safety.fetcher import make_fetcher

_CHANGERS: list[threading.Thread] = []
#: The request's own timeout, and how long a read may go on after the change. Shutting a connection does not wake a read that waits
#: for a silent host on Windows: there it ends at the request's timeout, under the same name and with nothing kept.
_TIMEOUT_S = 15
_SILENT_ENDS_WITHIN_S = 8 if os.name != "nt" else _TIMEOUT_S + 8


@pytest.fixture
def change(monkeypatch, tmp_path):
    """Switch protected mode on, the way a save does."""
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    for name in ("OO_FETCH_MODE", "OO_HTTP_PROXY", "OO_HTTP_PROXIES", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    # The stand-in host is on this machine, which the fetcher refuses by design; only that refusal is lifted.
    monkeypatch.setattr(EthicalFetcher, "_guard_target", lambda self, hostname: self.refuse_changed_transport())
    monkeypatch.setenv("OO_SSRF_CONNECT_GUARD", "0")

    def _change() -> None:
        monkeypatch.setenv("OO_HTTP_PROXY", "socks5h://127.0.0.1:9050")
        monkeypatch.setenv("OO_FETCH_MODE", "protected")
        tw.bump()

    yield _change
    while _CHANGERS:  # none may set the mode after this test's settings are put back
        _CHANGERS.pop().join(15)


@pytest.fixture
def host():
    """``serve(head, drips)``: a loopback host that sends ``head``, then a byte every 0.1 s, or nothing more."""
    socks = []

    def _serve(head: bytes, drips: bool):
        sock = socket.create_server(("127.0.0.1", 0))
        socks.append(sock)
        reading = threading.Event()

        def _run():
            try:
                conn, _ = sock.accept()
                with conn:
                    conn.recv(65536)
                    conn.sendall(head)
                    reading.set()
                    for _ in range(200):
                        time.sleep(0.1)
                        if drips:
                            conn.sendall(b"#")
            except OSError:
                pass

        threading.Thread(target=_run, name="oo-test-host", daemon=True).start()
        return f"http://127.0.0.1:{sock.getsockname()[1]}", reading

    yield _serve
    for sock in socks:
        sock.close()


_RULES = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nUser-agent: *\n"
_MOVED = b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nConnection: close\r\n\r\n#"


def _change_during(reading, change):
    def _wait():
        reading.wait(10)
        time.sleep(0.4)
        change()

    _CHANGERS.append(threading.Thread(target=_wait, name="oo-test-change", daemon=True))
    _CHANGERS[-1].start()


@pytest.mark.parametrize("drips", [True, False])
@pytest.mark.parametrize("head", [_RULES, _MOVED])
def test_the_read_ends_under_its_own_name_and_nothing_is_kept(change, host, head, drips):
    base, reading = host(head, drips)
    fetcher = make_fetcher(min_interval_s=0.0, max_retries=0, timeout=_TIMEOUT_S)
    _change_during(reading, change)
    began = time.monotonic()
    with pytest.raises(TransportChanged) as caught:
        fetcher.fetch(base + "/page", require_html=False)
    assert time.monotonic() - began < (8 if drips else _SILENT_ENDS_WITHIN_S)
    assert ingest.KILL_SWITCH_REFUSAL not in str(caught.value) and transport_stopped(fetcher)
    assert fetcher._robots == {} and fetcher._robots_fails == {} and fetcher._robots_cause == {}


def test_a_change_the_run_of_this_thread_sees_ends_it_too(change, host):
    base, reading = host(_RULES, False)
    fetcher = make_fetcher(min_interval_s=0.0, max_retries=0, timeout=_TIMEOUT_S)
    fetcher.transport_watch = None
    _change_during(reading, change)
    began = time.monotonic()
    with tw.run(tw.TransportWatch(transport=tw.DIRECT)), pytest.raises(TransportChanged):
        fetcher.fetch(base + "/page", require_html=False)
    assert time.monotonic() - began < _SILENT_ENDS_WITHIN_S and fetcher._robots == {}


@pytest.mark.parametrize("also_a_stop", [False, True])
def test_a_connection_that_cannot_be_shut_from_outside_ends_at_the_next_byte(change, host, monkeypatch, also_a_stop):
    monkeypatch.setattr("urllib3.response.HTTPResponse.shutdown", lambda self: None)
    base, reading = host(_RULES, True)
    fetcher = make_fetcher(min_interval_s=0.0, max_retries=0, timeout=_TIMEOUT_S)
    _change_during(reading, lambda: (change(), ingest.activate_kill_switch() if also_a_stop else None))
    began = time.monotonic()
    with pytest.raises(ingest.FetchFailed) as caught:
        fetcher.fetch(base + "/page", require_html=False)
    assert time.monotonic() - began < 8 and fetcher._robots == {}
    assert (ingest.KILL_SWITCH_REFUSAL in str(caught.value)) is also_a_stop


@pytest.mark.parametrize("which", ["preflight", "feed_preflight"])
def test_the_two_checks_of_a_source_blame_nobody(change, host, monkeypatch, which):
    from src.monitoring import feed_preflight, preflight

    base, reading = host(_RULES, False)
    fetcher = make_fetcher(min_interval_s=0.0, max_retries=0, timeout=_TIMEOUT_S)
    real = EthicalFetcher._guarded_redirect_get
    monkeypatch.setattr(EthicalFetcher, "_guarded_redirect_get",
                        lambda self, url, **kwargs: real(self, url.replace("https://site.example", base), **kwargs))
    _change_during(reading, change)
    if which == "preflight":
        rec = preflight._check_one(fetcher, SimpleNamespace(id=1, domain="site.example"))
    else:
        rec = feed_preflight._check_host_robots(fetcher, "site.example")
    assert rec["robots"] == "skipped_offline" and rec["skipped_offline"] is True
    assert ingest.KILL_SWITCH_REFUSAL not in str(rec) and transport_stopped(fetcher)
