"""Row 484 (R858): the connect-time check fails closed on a host it cannot read.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``check_connect_target`` returned early when ``_as_ip`` could not read the host, and CPython's
C ``connect`` resolves such a host itself, out of sight of the guarded ``getaddrinfo``: a raw
``socket.connect(("2130706433", port))`` reached a loopback listener mid-fetch. The ruling:

* a legacy numeric spelling (decimal, hex, octal, short dotted, anything ``inet_aton`` reads) is
  refused outright, never normalised -- everywhere, ``create_connection`` included;
* any other host that is not a canonical IP literal is refused at ``socket.connect`` /
  ``connect_ex`` / the proactor; the one caller that legitimately hands a NAME to the socket
  layer is ``socket.create_connection``'s outer call, which resolves it through the guarded
  ``getaddrinfo`` (every answer checked) and connects to the numeric answer (checked again);
* no route that worked before breaks: a direct fetch, a fetch through a loopback HTTP proxy and
  the existing guard suite all pass (tests/test_ssrf_connect_guard.py drives them).

A spy over every connect check during 8,845 fetch, proxy, Tor, airplane, scheduler and feed tests
found NO connect handed a name inside a live scope: urllib3 resolves through ``getaddrinfo`` and
connects to the numeric answer, PySocks connects to its proxy by address, and a hostname proxy
stands the guard down with a stated reason (unchanged).
"""

from __future__ import annotations

import http.server
import socket
import threading
from collections.abc import Iterator

import pytest

import src.ingest.airplane as ap
from src.ingest import EthicalFetcher, clear_kill_switch
from src.ingest.ssrf_guard import BlockedConnectTarget, check_connect_target, connect_scope


@pytest.fixture
def loopback_port() -> Iterator[int]:
    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b"<html><body>INTERNAL</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a: object) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield int(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


@pytest.fixture
def guard() -> Iterator[None]:
    was = ap.is_installed()
    ap.ensure_connect_guard_installed()
    clear_kill_switch()
    try:
        yield
    finally:
        if not was:
            ap.uninstall_airplane_socket_guard()


_LEGACY = ["2130706433", "0x7f000001", "0177.0.0.1", "0177.1", "127.1", "0x7f.1", "0x7f.0.0.1", "127.0.0.1 x",
           "1681915905", "100.4194305", "0"]


@pytest.mark.parametrize("host", _LEGACY)
def test_a_legacy_numeric_spelling_is_refused_at_connect(host):
    with connect_scope(enabled=True, proxies=None) as scope, pytest.raises(BlockedConnectTarget, match="legacy numeric"):
        check_connect_target((host, 80))
    assert scope.refusals


@pytest.mark.parametrize("host", _LEGACY)
def test_a_legacy_numeric_spelling_is_refused_even_on_the_create_connection_path(host):
    with connect_scope(enabled=True, proxies=None), pytest.raises(BlockedConnectTarget, match="legacy numeric"):
        check_connect_target((host, 80), name_allowed=True)


@pytest.mark.parametrize("host", [b"2130706433", bytearray(b"127.0.0.1"), memoryview(b"0x7f000001"),
                                  bytearray(b"example.com"), b"\xff\xfe", "", "   ", 2130706433, None, ("127.0.0.1",)])
def test_a_host_of_another_type_or_unreadable_bytes_is_refused(host):
    with connect_scope(enabled=True, proxies=None), pytest.raises(BlockedConnectTarget):
        check_connect_target((host, 80))


def test_a_name_handed_straight_to_connect_is_refused():
    with connect_scope(enabled=True, proxies=None), pytest.raises(BlockedConnectTarget, match="cannot read"):
        check_connect_target(("feeds.example.com", 443))


def test_a_name_on_the_create_connection_path_is_left_to_the_guarded_resolver():
    with connect_scope(enabled=True, proxies=None) as scope:
        check_connect_target(("feeds.example.com", 443), name_allowed=True)
    assert scope.refusals == []


def test_a_canonical_public_literal_still_passes_and_is_counted():
    with connect_scope(enabled=True, proxies=None) as scope:
        check_connect_target(("93.184.216.34", 443))
        check_connect_target(("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0))
    assert scope.connects_checked == 2 and scope.refusals == []


def test_outside_a_fetch_scope_nothing_changes():
    check_connect_target(("2130706433", 80))  # inert unless a guarded fetch is running on this thread


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", bytearray(b"127.0.0.1")])
def test_the_raw_socket_connect_that_reached_loopback_is_refused(guard, loopback_port, host):
    """The reproduction: these reached a 127.0.0.1 listener through the real patched connect."""
    with connect_scope(enabled=True, proxies=None):
        sock = socket.socket()
        try:
            with pytest.raises(BlockedConnectTarget):
                sock.connect((host, loopback_port))
            with pytest.raises(BlockedConnectTarget):
                sock.connect_ex((host, loopback_port))
        finally:
            sock.close()


@pytest.fixture
def named_resolver() -> Iterator[None]:
    """``named.test`` answers loopback. Installed as ``airplane._orig_getaddrinfo`` BEFORE the guard
    and restored before it is uninstalled, the order the conftest leak check asks for."""
    was = ap.is_installed()
    saved = ap._orig_getaddrinfo

    def _resolver(host, port, *a, **k):  # type: ignore[no-untyped-def]
        if host == "named.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port or 0))]
        return saved(host, port, *a, **k)

    ap._orig_getaddrinfo = _resolver  # type: ignore[assignment]
    ap.ensure_connect_guard_installed()
    clear_kill_switch()
    try:
        yield
    finally:
        ap._orig_getaddrinfo = saved  # type: ignore[assignment]
        if not was:
            ap.uninstall_airplane_socket_guard()


def test_create_connection_by_name_still_works_and_its_answers_are_checked(named_resolver, loopback_port):
    """The legitimate caller: a name resolved through the guarded getaddrinfo. A public answer would
    connect; this one answers loopback, so the RESOLUTION check refuses it -- the name was never let
    through unchecked."""
    with connect_scope(enabled=True, proxies=None) as scope, pytest.raises(BlockedConnectTarget):
        socket.create_connection(("named.test", loopback_port), timeout=2)
    assert scope.resolutions_checked >= 1


def test_a_fetch_through_a_loopback_proxy_still_works(guard, loopback_port, monkeypatch):
    """A working configuration the ruling forbids breaking: the proxy is a canonical literal."""
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{loopback_port}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    fetcher = EthicalFetcher(respect_robots=False, min_interval_s=0.0, timeout=5)
    result = fetcher.fetch("http://93.184.216.34/")
    assert result.status_code == 200


#: Row 484's first security read: ``_as_ip`` forgives these, the C connect does not and resolves the whole
#: string as a NAME through the unguarded libc resolver ("1.1.1.1%.attacker.example" connected wherever the
#: attacker's DNS answered). The connect check reads the text exactly as the socket layer will.
_NOT_AS_WRITTEN = ["1.1.1.1%.attacker.example", "1.1.1.1%x", "[1.1.1.1]", " 1.1.1.1", "1.1.1.1 ",
                   "93.184.216.34\n", "[::ffff:1.1.1.1%x.evil]", "2606:2800:220:1::1%.evil.example",
                   "2606:2800:220:1::1%", b"[1.1.1.1]", bytearray(b"1.1.1.1%x")]


@pytest.mark.parametrize("host", _NOT_AS_WRITTEN)
def test_an_address_the_socket_layer_would_read_as_a_name_is_refused(host):
    with connect_scope(enabled=True, proxies=None) as scope, pytest.raises(BlockedConnectTarget):
        check_connect_target((host, 443))
    assert scope.refusals


@pytest.mark.parametrize("host", ["1.1.1.1%.attacker.example", "1.1.1.1%x"])
def test_on_the_create_connection_path_such_a_name_is_left_to_the_guarded_resolver(host):
    """create_connection resolves through the GUARDED getaddrinfo, so a name there is checked by its answers."""
    with connect_scope(enabled=True, proxies=None):
        check_connect_target((host, 443), name_allowed=True)


@pytest.mark.parametrize("host", ["[1.1.1.1]", " 1.1.1.1", "1.1.1.1 "])
def test_a_bracketed_or_padded_ipv4_reads_as_a_legacy_spelling_and_is_refused_everywhere(host):
    with connect_scope(enabled=True, proxies=None), pytest.raises(BlockedConnectTarget, match="legacy numeric"):
        check_connect_target((host, 443), name_allowed=True)


def test_an_ipv6_zone_that_is_an_interface_name_still_passes():
    with connect_scope(enabled=True, proxies=None) as scope:
        check_connect_target(("2606:2800:220:1:248:1893:25c8:1946%eth0", 443, 0, 2))
        check_connect_target(("2606:2800:220:1:248:1893:25c8:1946%2", 443, 0, 2))
    assert scope.refusals == []


def test_a_proxy_written_in_a_form_the_socket_layer_reads_as_a_name_is_not_allowlisted_as_an_address():
    from src.ingest.ssrf_guard import _proxy_endpoints

    allowed, reason = _proxy_endpoints({"http": "http://1.1.1.1%25x.evil:8080"})
    assert ("1.1.1.1", 8080) not in allowed


def test_a_name_spelled_as_an_allowlisted_proxy_address_still_has_its_answers_checked():
    """Row 484's second read: the proxy skip in check_resolution read the asked host with _as_ip, so
    "<proxy literal>%.evil" skipped the answer check while a local-resolving SOCKS client resolved it."""
    import socket as _s

    from src.ingest.ssrf_guard import check_resolution

    answer = [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
    with connect_scope(enabled=True, proxies={"https": "socks5://93.184.216.34:1080"}) as scope:
        check_resolution("93.184.216.34", answer)  # the proxy literal itself is asked about: skipped
        with pytest.raises(BlockedConnectTarget):
            check_resolution("93.184.216.34%.evil.example", answer)
    assert scope.refusals
