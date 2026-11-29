"""Row 485 (R859): a well-known NAT64 address is judged by the IPv4 address it carries.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``64:ff9b::/96`` (RFC 6052) sits inside ``::/8``, which Python counts as reserved, so the guard
refused every address in it -- and on an IPv6-only network that reaches IPv4 through DNS64 and
NAT64, every IPv4-only site resolves there. The ruling: judge such an address by its embedded
IPv4 address, refused exactly when the guard refuses that address, at resolution and at connect.
``64:ff9b:1::/48`` (local use) stays refused whatever it carries; no other prefix is unwrapped.
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

from src.ingest.ssrf_guard import (
    BlockedConnectTarget,
    check_connect_target,
    check_resolution,
    connect_scope,
    is_blocked_ip,
)

# One address from every class of IPv4 address the guard refuses.
_BLOCKED_V4 = {
    "this host 0/8": "0.0.0.1",
    "private 10/8": "10.1.2.3",
    "shared space 100.64/10": "100.64.0.1",
    "loopback 127/8": "127.0.0.1",
    "link-local / metadata 169.254/16": "169.254.169.254",
    "private 172.16/12": "172.16.5.4",
    "IETF protocol 192.0.0/24": "192.0.0.8",
    "documentation 192.0.2/24": "192.0.2.1",
    "private 192.168/16": "192.168.1.1",
    "benchmarking 198.18/15": "198.18.0.1",
    "documentation 198.51.100/24": "198.51.100.7",
    "documentation 203.0.113/24": "203.0.113.9",
    "multicast 224/4": "224.0.0.251",
    "reserved 240/4": "240.0.0.1",
    "broadcast": "255.255.255.255",
    "unspecified": "0.0.0.0",
}


def _nat64(v4: str) -> ipaddress.IPv6Address:
    return ipaddress.IPv6Address(int(ipaddress.ip_network("64:ff9b::/96").network_address) | int(ipaddress.IPv4Address(v4)))


@pytest.mark.parametrize("label", sorted(_BLOCKED_V4))
def test_a_blocked_v4_class_stays_blocked_behind_the_nat64_prefix(label):
    v4 = _BLOCKED_V4[label]
    assert is_blocked_ip(ipaddress.ip_address(v4))
    assert is_blocked_ip(_nat64(v4)), f"64:ff9b::{v4} ({label}) passes the guard"


@pytest.mark.parametrize("v4", ["93.184.216.34", "8.8.8.8", "100.63.255.255", "100.128.0.0", "1.1.1.1"])
def test_a_public_v4_address_behind_the_nat64_prefix_is_allowed(v4):
    assert not is_blocked_ip(_nat64(v4))


def test_the_prefix_is_matched_exactly_and_no_other_prefix_is_unwrapped():
    public = int(ipaddress.IPv4Address("93.184.216.34"))
    outside = [
        ipaddress.IPv6Address(int(ipaddress.IPv6Address("64:ff9b:1::")) | public),  # local-use /48 stays refused
        ipaddress.IPv6Address(int(ipaddress.IPv6Address("64:ff9b:0:0:0:1::")) | public),  # same /64, outside the /96
        ipaddress.IPv6Address(public),  # IPv4-compatible ::a.b.c.d
        ipaddress.IPv6Address((0x2002 << 112) | (public << 80)),  # 6to4
    ]
    for ip in outside:
        assert is_blocked_ip(ip), f"{ip} passes: only 64:ff9b::/96 is judged by what it carries"


def test_a_scope_id_does_not_change_the_answer():
    assert is_blocked_ip(ipaddress.ip_address("64:ff9b::7f00:1%eth0"))
    assert not is_blocked_ip(ipaddress.ip_address("64:ff9b::5db8:d822%eth0"))


def test_the_same_answer_at_resolution_and_at_connect():
    with connect_scope(enabled=True, proxies=None) as scope:
        check_resolution("v6only.example", [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::5db8:d822", 443, 0, 0))])
        check_connect_target(("64:ff9b::5db8:d822", 443, 0, 0))
        with pytest.raises(BlockedConnectTarget):
            check_resolution("v6only.example", [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::a9fe:a9fe", 443, 0, 0))])
        with pytest.raises(BlockedConnectTarget):
            check_connect_target(("64:ff9b::6440:1", 443, 0, 0))
    assert scope.resolutions_checked == 2 and scope.connects_checked == 2


def test_the_fetcher_judges_a_nat64_literal_the_same_way():
    from src.ingest import BlockedTarget, EthicalFetcher, clear_kill_switch

    clear_kill_switch()
    fetcher = EthicalFetcher(respect_robots=False, min_interval_s=0.0, timeout=5)
    fetcher._guard_target("[64:ff9b::5db8:d822]")  # a public site through NAT64: allowed
    with pytest.raises(BlockedTarget):
        fetcher._guard_target("[64:ff9b::7f00:1]")


def test_one_blocked_nat64_answer_among_public_ones_refuses_the_whole_resolution():
    """A DNS64 answer list mixing a public NAT64 address with one embedding loopback is refused: every answer is
    checked, so a resolver cannot slip a private target in beside a public one."""
    answers = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::5db8:d822", 443, 0, 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::7f00:1", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
    ]
    with connect_scope(enabled=True, proxies=None) as scope, pytest.raises(BlockedConnectTarget):
        check_resolution("v6only.example", answers)
    assert scope.refusals
