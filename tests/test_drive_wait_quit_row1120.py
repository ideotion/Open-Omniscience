"""Row 1120 (Plan, R696): the waiting page's ``POST /quit`` is accepted only from that page.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

While the app waits for an unplugged data drive, a small stdlib server (src/safety/data_volume.py) serves a page with a Quit
button; the app's CSRF middleware never sees it. Its ``POST /quit`` ended the process for any page the user visited. Now it needs
the bound Host, an Origin equal to that server, and the per-start nonce in the served form. Driven against the real handler on a
throwaway loopback server.
"""

from __future__ import annotations

import http.client
import re
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from src.safety import data_volume as dv

NONCE = "n0nce-for-this-start"


@pytest.fixture()
def server():
    flag = threading.Event()
    current = {"state": {"state": "missing"}}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dv._waiting_handler(current, flag, "127.0.0.1", 0, NONCE))
    port = srv.server_address[1]
    srv.RequestHandlerClass = dv._waiting_handler(current, flag, "127.0.0.1", port, NONCE)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield port, flag
    srv.shutdown()
    srv.server_close()


def _post(port: int, body: bytes, headers: dict[str, str]) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", "/quit", body=body, headers={"Content-Type": "application/x-www-form-urlencoded", **headers})
        return conn.getresponse().status
    finally:
        conn.close()


def _page_nonce(port: int) -> str:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/")
        page = conn.getresponse().read().decode("utf-8")
    finally:
        conn.close()
    m = re.search(r'<input type="hidden" name="nonce" value="([^"]*)">', page)
    assert m, "the served form carries the nonce"
    return m.group(1)


def test_a_same_page_form_post_quits(server):
    port, flag = server
    nonce = _page_nonce(port)
    assert nonce == NONCE
    here = f"127.0.0.1:{port}"
    assert _post(port, f"nonce={nonce}".encode(), {"Host": here, "Origin": f"http://{here}"}) == 200
    assert flag.wait(5), "the handler answers first, then sets the flag"


@pytest.mark.parametrize(
    "case",
    ["cross_origin", "null_origin", "no_origin", "other_port_origin", "wrong_host", "wrong_host_port", "no_nonce", "wrong_nonce"],
)
def test_anything_else_is_refused_and_the_process_keeps_waiting(server, case):
    port, flag = server
    here = f"127.0.0.1:{port}"
    headers = {"Host": here, "Origin": f"http://{here}"}
    body = f"nonce={NONCE}".encode()
    if case == "cross_origin":
        headers["Origin"] = "https://evil.example"
    elif case == "null_origin":
        headers["Origin"] = "null"
    elif case == "no_origin":
        del headers["Origin"]
    elif case == "other_port_origin":
        headers["Origin"] = f"http://127.0.0.1:{port + 1}"
    elif case == "wrong_host":
        headers = {"Host": f"rebound.example:{port}", "Origin": f"http://rebound.example:{port}"}
    elif case == "wrong_host_port":
        headers = {"Host": f"127.0.0.1:{port + 1}", "Origin": f"http://127.0.0.1:{port + 1}"}
    elif case == "no_nonce":
        body = b""
    elif case == "wrong_nonce":
        body = b"nonce=guess"
    assert _post(port, body, headers) == 403
    assert not flag.is_set()


def test_the_nonce_is_fresh_per_start_and_not_empty():
    a, b = dv._new_nonce(), dv._new_nonce()
    assert a and b and a != b and len(a) >= 32
    src = Path(dv.__file__).read_text(encoding="utf-8")
    assert "_waiting_handler(current, quit_flag, host, port, _new_nonce())" in src  # each start makes its own
    assert not dv._quit_allowed("127.0.0.1:8000", "http://127.0.0.1:8000", b"nonce=", "127.0.0.1", 8000, "")


def test_localhost_is_the_same_loopback_server():
    assert dv._quit_allowed("localhost:8000", "http://localhost:8000", b"nonce=x", "127.0.0.1", 8000, "x")
    assert not dv._quit_allowed("localhost:8000", "http://127.0.0.1:8000", b"nonce=x", "127.0.0.1", 8000, "x")


@pytest.mark.parametrize("length", ["-1", "abc", str(dv._QUIT_BODY_MAX + 1)])
def test_a_bad_or_oversized_body_length_is_refused(server, length):
    port, flag = server
    here = f"127.0.0.1:{port}"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("POST", "/quit", skip_host=True, skip_accept_encoding=True)
        for k, v in {"Host": here, "Origin": f"http://{here}", "Content-Length": length}.items():
            conn.putheader(k, v)
        conn.endheaders()
        r = conn.getresponse()
        assert r.status == 403 and r.read() == dv._BODY_REFUSED.encode()
    finally:
        conn.close()
    assert not flag.is_set()


def test_the_page_is_not_served_to_a_rebound_name(server):
    port, _flag = server
    for path in ("/", "/api/health"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", path, headers={"Host": f"rebound.example:{port}"})
            r = conn.getresponse()
            body = r.read()
            assert r.status == 403 and b"nonce" not in body
            assert body == dv._HOST_REFUSED.encode()
        finally:
            conn.close()


def test_a_wildcard_bind_answers_loopback_and_address_literals_never_a_dns_name():
    for bound in ("0.0.0.0", "::"):
        for host in ("127.0.0.1:8000", "localhost:8000", "192.168.1.20:8000", "[::1]:8000"):
            assert dv._quit_allowed(host, f"http://{host}", b"nonce=x", bound, 8000, "x"), (bound, host)
        assert not dv._quit_allowed("rebound.example:8000", "http://rebound.example:8000", b"nonce=x", bound, 8000, "x")


def test_a_host_without_a_port_means_port_80():
    assert dv._quit_allowed("127.0.0.1", "http://127.0.0.1", b"nonce=x", "127.0.0.1", 80, "x")
    assert not dv._quit_allowed("127.0.0.1", "http://127.0.0.1", b"nonce=x", "127.0.0.1", 8000, "x")


def test_operator_listed_names_are_answered_as_by_the_app(monkeypatch):
    assert not dv._quit_allowed("omni.lan:8000", "http://omni.lan:8000", b"nonce=x", "0.0.0.0", 8000, "x")
    monkeypatch.setenv("OO_ALLOWED_HOSTS", "omni.lan, [fd00::5]")
    assert dv._quit_allowed("omni.lan:8000", "http://omni.lan:8000", b"nonce=x", "0.0.0.0", 8000, "x")
    assert dv._host_allowed("[fd00::5]:8000", "192.168.1.2", 8000) == "[fd00::5]:8000"


@pytest.mark.parametrize("host", ["[::1]x", "[1.2.3.4]:8000", "[::1]junk:8000", "[::1"])
def test_a_malformed_bracketed_host_is_refused(host):
    assert dv._host_allowed(host, "0.0.0.0", 8000) is None
    assert dv._host_allowed(host, "::1", 80) is None
