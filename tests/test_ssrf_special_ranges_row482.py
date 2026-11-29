"""Row 482 (R857): the shared SSRF predicate against the IANA special-purpose registries.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``is_blocked_ip`` leaned on Python's ``ipaddress`` predicates, and ``is_private`` does not
cover 100.64.0.0/10 (RFC 6598 shared address space: carrier-grade NAT, provider-internal hosts,
private overlay networks), so a feed or a name resolving there was fetched. This file walks
every range of the IANA IPv4 and IPv6 special-purpose registries, one test per range:

* a range that is NOT globally reachable is refused, at its first, second and last address,
  and the shared check is what both halves of the guard read (resolve time and connect time);
* a range the registry marks globally reachable (anycast services: PCP, TURN, AS112, AMT, the
  6to4 relay, ORCHIDv2, drone remote ID) is PINNED as passing, so a change to that list is
  a decision someone makes, never a side effect;
* a globally reachable entry Python files under a wider block is refused anyway: the DNS-SD
  anycast ``2001:1::3`` (inside ``2001::/23``). Pinned as REFUSED, so lifting it is a ruling. The
  well-known NAT64 prefix ``64:ff9b::/96`` is judged by the IPv4 address it carries (row 485);
* a blocked IPv4 address stays blocked when written as IPv4-mapped (``::ffff:``), NAT64
  (``64:ff9b::/96`` and ``64:ff9b:1::/48``), IPv4-compatible (``::a.b.c.d``) or 6to4
  (``2002:``) IPv6. The mapped and well-known NAT64 forms read the embedded address (a PUBLIC
  address carried there passes); the other three prefixes are refused whatever they embed.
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

# IANA IPv4 / IPv6 Special-Purpose Address Registries: every entry whose "Globally Reachable" is
# False (or N/A for a block that is never routed: this host, limited broadcast, reserved).
_NOT_GLOBAL = [
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.0.0/29", "192.0.0.8/32", "192.0.0.170/31", "192.0.2.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "240.0.0.0/4",
    "255.255.255.255/32",
    "::1/128", "::/128", "::ffff:0:0/96", "64:ff9b:1::/48", "100::/64", "100:0:0:1::/64", "2001::/23",
    "2001::/32", "2001:2::/48", "2001:10::/28", "2001:db8::/32", "2002::/16", "3fff::/20", "5f00::/16",
    "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",
]

# The registry's globally reachable entries: anycast services on the public internet. They pass
# on purpose (R857 rules only missing NON-routable ranges); a change here comes back as a ruling.
_GLOBAL = [
    "192.0.0.9/32", "192.0.0.10/32", "192.31.196.0/24", "192.52.193.0/24", "192.88.99.0/24", "192.88.99.2/32",
    "192.175.48.0/24", "2001:1::1/128", "2001:1::2/128", "2001:3::/32",
    "2001:4:112::/48", "2001:20::/28", "2001:30::/28", "2620:4f:8000::/48",
]


def _samples(cidr: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    net = ipaddress.ip_network(cidr)
    picks = {net.network_address, net.broadcast_address}
    if net.num_addresses > 2:
        picks.add(net.network_address + 1)
    return sorted(picks)


@pytest.mark.parametrize("cidr", _NOT_GLOBAL)
def test_a_range_that_is_not_globally_reachable_is_refused(cidr):
    for ip in _samples(cidr):
        assert is_blocked_ip(ip), f"{ip} ({cidr}) passes the guard"


@pytest.mark.parametrize("cidr", _GLOBAL)
def test_a_globally_reachable_special_range_is_pinned_as_passing(cidr):
    for ip in _samples(cidr):
        assert not is_blocked_ip(ip), f"{ip} ({cidr}) is refused: a change to this list needs a ruling"


# Globally reachable in the registry, refused because a wider block Python knows contains it.
_GLOBAL_BUT_REFUSED = ["2001:1::3/128"]  # 64:ff9b::/96 is judged by its embedded v4 since row 485 (R859)


@pytest.mark.parametrize("cidr", _GLOBAL_BUT_REFUSED)
def test_a_globally_reachable_entry_inside_a_wider_block_is_pinned_as_refused(cidr):
    for ip in _samples(cidr):
        assert is_blocked_ip(ip), f"{ip} ({cidr}) now passes: lifting it needs a ruling"


def test_only_the_mapped_and_well_known_nat64_forms_read_the_embedded_address():
    public = "93.184.216.34"
    assert not is_blocked_ip(ipaddress.ip_address(f"::ffff:{public}"))
    assert not is_blocked_ip(ipaddress.ip_address(f"64:ff9b::{public}"))
    for form in _v6_forms(public)[2:]:  # local-use NAT64 /48, IPv4-compatible, 6to4: the prefix decides
        assert is_blocked_ip(ipaddress.ip_address(form)), f"{form} passes: the prefix rule changed"


_BLOCKED_V4 = ["100.64.0.1", "100.127.255.254", "10.0.0.1", "127.0.0.1", "169.254.169.254", "192.168.1.1",
               "172.16.0.1", "0.0.0.0"]


def _v6_forms(v4: str) -> list[str]:
    n = int(ipaddress.IPv4Address(v4))
    six_to_four = ipaddress.IPv6Address((0x2002 << 112) | (n << 80))
    return [f"::ffff:{v4}", f"64:ff9b::{v4}", f"64:ff9b:1::{v4}", f"::{v4}", str(six_to_four)]


@pytest.mark.parametrize("v4", _BLOCKED_V4)
def test_a_blocked_v4_address_stays_blocked_in_every_v6_writing(v4):
    assert is_blocked_ip(ipaddress.ip_address(v4))
    for form in _v6_forms(v4):
        assert is_blocked_ip(ipaddress.ip_address(form)), f"{form} passes the guard"


def test_shared_address_space_is_refused_at_resolve_time_and_at_connect_time():
    """R857 names both halves: a name resolving into 100.64/10, and a connect handed one."""
    with connect_scope(enabled=True, proxies=None):
        with pytest.raises(BlockedConnectTarget):
            check_resolution("overlay.example", [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", 443))])
        with pytest.raises(BlockedConnectTarget):
            check_connect_target(("100.100.100.100", 443))
        with pytest.raises(BlockedConnectTarget):
            check_connect_target(("::ffff:100.64.0.1", 443, 0, 0))


def test_the_fetcher_refuses_a_shared_space_literal_before_any_lookup():
    from src.ingest import BlockedTarget, EthicalFetcher, clear_kill_switch

    clear_kill_switch()
    fetcher = EthicalFetcher(respect_robots=False, min_interval_s=0.0, timeout=5)
    with pytest.raises(BlockedTarget):
        fetcher._guard_target("100.64.0.1")
    with pytest.raises(BlockedTarget):
        fetcher._guard_target("[::ffff:100.64.0.1]")


def test_a_public_address_still_passes():
    for ip in ("93.184.216.34", "100.63.255.255", "100.128.0.0", "2606:4700::1111", "::ffff:93.184.216.34"):
        assert not is_blocked_ip(ipaddress.ip_address(ip)), ip
