"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Rows 1176/1177: while the app waits for its data drive, the waiting page is served on the app's own address.
``ThreadingHTTPServer`` binds IPv4 only, so ``OO_HOST=::1`` (or ``::``) failed as if the port were taken and no page
showed; and the address was printed as ``http://::1:8000/``, which is not a URL. Now an IPv6 literal gets an IPv6-only
socket (like the app's own server), and the printed address puts it in brackets.
"""

from __future__ import annotations

import http.client
import socket
import threading

import pytest

from src.safety import data_volume as dv


def test_the_printed_address_brackets_an_ipv6_literal():
    assert dv._url_netloc("::1", 8000) == "[::1]:8000"
    assert dv._url_netloc("[::1]", 8000) == "[::1]:8000"
    assert dv._url_netloc("::", 8123) == "[::]:8123"
    assert dv._url_netloc("127.0.0.1", 8000) == "127.0.0.1:8000"
    assert dv._url_netloc("localhost", 8000) == "localhost:8000"


def _ipv6_loopback() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


def test_an_ipv6_literal_gets_the_ipv6_only_server_without_binding():
    # Runs on IPv4-only machines too: the choice of server, not the bind.
    for host in ("::1", "[::1]", "::", " ::1 "):
        assert dv._server_class(host) is dv._WaitingServerV6, host
        assert dv._server_class(host).address_family == socket.AF_INET6
    for host in ("127.0.0.1", "0.0.0.0", "localhost"):
        assert dv._server_class(host) is dv.ThreadingHTTPServer, host


class _Stop(Exception):
    pass


@pytest.mark.parametrize("host, shown", [("::1", "http://[::1]:8123/"), ("127.0.0.1", "http://127.0.0.1:8123/")])
def test_wait_for_volume_binds_through_the_server_choice_and_prints_a_url(monkeypatch, caplog, host, shown):
    calls = []

    class _Stub:
        def serve_forever(self):
            return None

    def fake_server(h, p, handler):
        calls.append((h, p))
        return _Stub()

    def stop():
        raise _Stop

    monkeypatch.setenv("OO_HOST", host)
    monkeypatch.setenv("OO_PORT", "8123")
    monkeypatch.setattr(dv, "_waiting_server", fake_server)
    monkeypatch.setattr(dv, "record_incident", lambda *a, **k: None)
    monkeypatch.setattr(dv, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(dv, "probe", stop)
    caplog.set_level("WARNING", logger=dv._LOG.name)
    with pytest.raises(_Stop):
        dv.wait_for_volume({"state": "missing", "detail": "x"})
    assert calls == [(host, 8123)]
    assert shown in caplog.text


@pytest.mark.skipif(not _ipv6_loopback(), reason="this machine has no IPv6 loopback")
@pytest.mark.parametrize("host", ["::1", "[::1]"])
def test_the_waiting_page_binds_and_answers_on_ipv6_loopback(host):
    state = {"state": {"state": "missing", "detail": "x"}}
    server = dv._waiting_server(host, 0, dv._waiting_handler(state, threading.Event(), host, 0, "n" * 32))
    serving = False
    try:
        assert server.address_family == socket.AF_INET6
        assert server.socket.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
        port = server.server_address[1]
        # The Host check needs the real port, known only after the bind.
        server.RequestHandlerClass = dv._waiting_handler(state, threading.Event(), host, port, "n" * 32)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        serving = True
        conn = http.client.HTTPConnection("::1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"[::1]:{port}"})
        assert conn.getresponse().status == 200
        conn.close()
    finally:
        if serving:   # shutdown() waits for serve_forever, so it would hang if that never started
            server.shutdown()
        server.server_close()


@pytest.mark.skipif(not _ipv6_loopback(), reason="this machine has no IPv6 loopback")
def test_a_wildcard_ipv6_bind_does_not_answer_ipv4():
    state = {"state": {"state": "missing", "detail": "x"}}
    server = dv._waiting_server("::", 0, dv._waiting_handler(state, threading.Event(), "::", 0, "n" * 32))
    try:
        port = server.server_address[1]
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
    finally:
        server.server_close()


def test_an_ipv4_bind_is_unchanged():
    handler = dv._waiting_handler({"state": {"state": "missing", "detail": "x"}}, threading.Event(), "127.0.0.1", 0, "n" * 32)
    server = dv._waiting_server("127.0.0.1", 0, handler)
    try:
        assert server.address_family == socket.AF_INET
    finally:
        server.server_close()
