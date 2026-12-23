"""Row 1281: the guard that fails any test connecting outside this machine (tests/real_egress_guard.py)."""

from __future__ import annotations

import socket
import threading

import pytest

from tests import real_egress_guard as guard


@pytest.mark.parametrize(
    "address",
    ["/tmp/x.sock", ("127.0.0.1", 8080), ("127.8.9.10", 1), ("::1", 80, 0, 0), ("0.0.0.0", 80), ("::", 80, 0, 0),
     ("::ffff:127.0.0.1", 80, 0, 0), ("localhost", 80)],
)
def test_loopback_and_unix_paths_are_inside(address):
    assert guard.outside(address) is None


@pytest.mark.parametrize(
    "address", [("192.0.2.1", 443), ("8.8.8.8", 53), ("2001:db8::1", 443, 0, 0), ("10.0.0.1", 80), ("example.com", 80)]
)
def test_every_other_address_is_outside(address):
    assert guard.outside(address) is not None


def test_the_environments_proxy_counts_as_outside_even_on_loopback(monkeypatch):
    monkeypatch.setattr(guard, "_PROXIES", frozenset({("127.0.0.1", 36583)}))
    assert "proxy" in guard.outside(("127.0.0.1", 36583))
    assert "proxy" in guard.outside(("localhost", 36583))
    assert guard.outside(("127.0.0.1", 36584)) is None


def test_the_proxy_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pw@localhost:3128")
    monkeypatch.setenv("http_proxy", "10.1.2.3:8080")
    assert {("127.0.0.1", 3128), ("10.1.2.3", 8080)} <= guard._environment_proxies()


def test_a_connect_outside_from_a_thread_is_refused_before_the_network_and_names_the_test(request):
    errors: list[BaseException] = []

    def reach() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            try:
                s.connect(("192.0.2.1", 9))  # TEST-NET-1: never routed; the guard refuses before the system call
            except OSError as exc:
                errors.append(exc)

    thread = threading.Thread(target=reach, name="oo-test-reach")
    thread.start()
    thread.join(5)
    hits = guard.end()  # take the record this test made on purpose, so its own teardown does not fail it
    guard.begin(request.node.nodeid, allowed=False)
    assert errors and isinstance(errors[0], guard.RealEgressInTestError)
    assert hits == [(request.node.nodeid, "192.0.2.1:9", "oo-test-reach")]
    assert "192.0.2.1:9" in guard.describe(hits) and request.node.nodeid in guard.describe(hits)


class _Inet:
    family = socket.AF_INET


@pytest.mark.allow_real_egress(reason="row 1281: proves the opt-in exempts a test; no connection is made")
def test_a_test_that_opts_in_with_a_reason_is_not_refused(request):
    guard._audit("socket.connect", (_Inet(), ("192.0.2.1", 9)))  # the hook's own check, without a socket
    assert guard.end() == []
    # The same call without the opt-in is refused, so the line above cannot pass for another reason.
    guard.begin(request.node.nodeid, allowed=False)
    with pytest.raises(guard.RealEgressInTestError):
        guard._audit("socket.connect", (_Inet(), ("192.0.2.1", 9)))
    assert len(guard.end()) == 1
    guard.begin(request.node.nodeid, allowed=True)


def test_a_datagram_sent_outside_without_a_connect_is_refused_and_named(request):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s, pytest.raises(guard.RealEgressInTestError):
        s.sendto(b"x", ("192.0.2.1", 9))
    hits = guard.end()
    guard.begin(request.node.nodeid, allowed=False)
    assert [target for _, target, _ in hits] == ["192.0.2.1:9"]


def test_a_family_that_is_not_internet_is_left_alone():
    class _Netlink:
        family = getattr(socket, "AF_NETLINK", 16)

    guard._audit("socket.connect", (_Netlink(), (0, 0)))  # a netlink (pid, groups) pair: no host, no network
    assert guard.end() == []
