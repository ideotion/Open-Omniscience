"""Row 1281: no test may open a real connection outside this machine.

A test that went online for real once let the Wikipedia live lane connect to stream.wikimedia.org from a background
thread, where the error was swallowed and nothing failed. This guard is an audit hook on CPython's ``socket.connect``
event (and ``socket.sendto``/``socket.sendmsg``, a datagram sent without a connect), so it replaces none of the socket functions the suite pins and patches; it sees the address the operating system
is asked to connect to, after any stand-in a test put in front of it.

Allowed, and only these: an AF_UNIX path, and a loopback or unspecified address (127.0.0.0/8, ::1, 0.0.0.0, ::), unless
that address is the proxy the environment names (``HTTPS_PROXY`` and the like, read once at import, before any test sets
its own): a connection to it IS a connection out, wherever it runs. With no proxy set (CI), any other address is outside.
Every other connect is refused with :class:`RealEgressInTestError` (an ``OSError``) and recorded, and the test that was
running fails at its teardown by name, with the target and the thread, even when the connect was made, and the error
swallowed, in a thread of its own. A test that must reach a real outside address is exempt only with
``@pytest.mark.allow_real_egress(reason="...")``, the reason written out.

Not covered, by design of a per-process hook on these events: a child process the suite starts; a socket opened inside a C
library (DuckDB's httpfs, say); and a DNS query (``getaddrinfo``, and the lookup ``connect`` makes for a host NAME before
the hook sees it), which leaks the name but carries no data. A connect made by another fixture between tests, or by a
thread a test left behind, is reported at the next test that runs, or at the end of the session if none does.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import sys
import threading
import urllib.parse

MARKER = "allow_real_egress"


class RealEgressInTestError(OSError):
    """A test tried to open a real connection outside this machine (row 1281)."""


def _same_host(host: str) -> str:
    """One spelling for the loopback names a proxy setting and a connect can use for the same place."""
    return "127.0.0.1" if host in ("localhost", "127.0.0.1", "::1", "::ffff:127.0.0.1") else host


def _environment_proxies() -> frozenset[tuple[str, int]]:
    found = set()
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = os.environ.get(name, "")
        if not value:
            continue
        parts = urllib.parse.urlsplit(value if "://" in value else f"http://{value}")
        if parts.hostname:
            try:
                port = parts.port or (443 if parts.scheme == "https" else 1080 if parts.scheme.startswith("socks") else 80)
            except ValueError:
                continue
            found.add((_same_host(parts.hostname), port))
    return frozenset(found)


_PROXIES = _environment_proxies()
_state = {"current": None, "allowed": False, "hits": []}
_lock = threading.Lock()


def outside(address: object) -> str | None:  # an AF_INET or AF_INET6 address
    """The target as text when ``address`` (a ``socket.connect``, ``sendto`` or ``sendmsg`` address) is outside this machine, else None."""
    if not isinstance(address, tuple) or len(address) < 2:
        return None  # AF_UNIX (a path) and the like: never a network
    host, port = str(address[0]), address[1]
    if (_same_host(host), port) in _PROXIES:
        return f"{host}:{port} (the environment's proxy)"
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None if host == "localhost" else f"{host}:{port}"
    if ip.is_loopback or ip.is_unspecified:
        return None
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and mapped.is_loopback:
        return None
    return f"{host}:{port}"


_WATCHED = frozenset({"socket.connect", "socket.sendto", "socket.sendmsg"})
_INET = frozenset({socket.AF_INET, socket.AF_INET6})


def _audit(event: str, args: tuple) -> None:
    if event not in _WATCHED:
        return
    if getattr(args[0], "family", None) not in _INET:
        return  # AF_UNIX, netlink, packet, vsock: never a connection out of the machine
    target = outside(args[1])
    if target is None:
        return
    with _lock:
        if _state["allowed"]:
            return
        _state["hits"].append((_state["current"] or "(between tests)", target, threading.current_thread().name))
    raise RealEgressInTestError(f"a test tried to connect outside this machine: {target} (row 1281; tests/real_egress_guard.py)")


def install() -> None:
    """Once per process (an audit hook cannot be removed)."""
    if not getattr(sys, "_oo_real_egress_guard", False):
        sys.addaudithook(_audit)
        sys._oo_real_egress_guard = True  # type: ignore[attr-defined]


def begin(nodeid: str, allowed: bool) -> list[tuple[str, str, str]]:
    """Start a test; returns hits recorded since the last test ended (a thread left running)."""
    with _lock:
        left = list(_state["hits"])
        _state.update(current=nodeid, allowed=allowed, hits=[])
    return left


def end() -> list[tuple[str, str, str]]:
    with _lock:
        hits = list(_state["hits"])
        _state.update(current=None, allowed=False, hits=[])
    return hits


def describe(hits: list[tuple[str, str, str]]) -> str:
    return "; ".join(f"{test} connected to {target} from thread {thread!r}" for test, target, thread in hits)


def leftover() -> list[tuple[str, str, str]]:
    """Hits recorded after the last test ended (read at the end of the session)."""
    with _lock:
        hits = list(_state["hits"])
        _state["hits"] = []
    return hits
