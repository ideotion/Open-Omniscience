"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Rows 1176/1177: while the app waits for its data drive, the waiting page is served on the app's own address.
``ThreadingHTTPServer`` binds IPv4 only, so ``OO_HOST=::1`` (or ``::``) failed as if the port were taken and no page
showed; and the address was printed as ``http://::1:8000/``, which is not a URL. Now an IPv6 literal gets an IPv6
socket, and the printed address puts it in brackets.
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


@pytest.mark.skipif(not _ipv6_loopback(), reason="this machine has no IPv6 loopback")
@pytest.mark.parametrize("host", ["::1", "[::1]"])
def test_the_waiting_page_binds_and_answers_on_ipv6_loopback(host):
    handler = dv._waiting_handler({"state": {"state": "missing", "detail": "x"}}, threading.Event(), host, 0, "n" * 32)
    server = dv._waiting_server(host, 0, handler)
    try:
        assert server.address_family == socket.AF_INET6
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        conn = http.client.HTTPConnection("::1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"[::1]:{port}"})
        assert conn.getresponse().status in (200, 503)
        conn.close()
    finally:
        server.shutdown()
        server.server_close()


def test_an_ipv4_bind_is_unchanged():
    handler = dv._waiting_handler({"state": {"state": "missing", "detail": "x"}}, threading.Event(), "127.0.0.1", 0, "n" * 32)
    server = dv._waiting_server("127.0.0.1", 0, handler)
    try:
        assert server.address_family == socket.AF_INET
    finally:
        server.server_close()
