"""Row 1327: the host of a proxied request is judged by its text, and nothing is looked up to do it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import socket

import pytest

from src.ingest.ssrf_guard import BlockedConnectTarget, refuse_local_through_proxy


@pytest.fixture(autouse=True)
def no_lookup(monkeypatch):
    def _refuse(*_a, **_k):
        raise AssertionError("a name was looked up on this computer")

    monkeypatch.setattr(socket, "getaddrinfo", _refuse)
    monkeypatch.setattr(socket, "gethostbyname", _refuse)


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.1.1", "[::1]", "::1", "127.1", "2130706433", "\uff11\uff12\uff17.0.0.1",
        "localhost", "LOCALHOST.", "printer.local", "router", "nas.lan", "fritz.box", "", "a b.example",
    ],
)
def test_a_local_host_is_refused(host):
    with pytest.raises(BlockedConnectTarget):
        refuse_local_through_proxy(host)


@pytest.mark.parametrize(
    "host", ["example.org", "EXAMPLE.org.", "b\u00fccher.example", "news_1.example.org", "a" * 56 + ".onion", "8.8.8.8", "[2606:4700::1111]"]
)
def test_a_public_host_passes(host):
    refuse_local_through_proxy(host)
