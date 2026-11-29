"""Row 493 (R860): a datagram sent inside a fetch meets the same target check as a stream connect.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Found by row 484's security reads (it predates R858): inside a live fetch scope ``sendto`` and ``sendmsg`` got only
the airplane check, so ``udp.sendto(b"x", ("localhost", port))`` reached a 127.0.0.1 listener while the app was
online. Now ``_datagram_rule`` -- the one point ``sendto``, ``sendmsg`` and the proactor's ``sendto`` share -- runs
``check_connect_target`` (fail closed on a name or an unreadable host, R858) and the local AI's loopback check, both
inert outside their scope. ``connect`` on a datagram socket already went through ``_guarded_connect``.

THE SYSTEM'S OWN NAME RESOLUTION IS NOT A PYTHON DATAGRAM. ``src`` has no ``sendto``/``sendmsg``/``SOCK_DGRAM`` user
and no Python DNS library is installed; a name is resolved by libc's ``getaddrinfo`` (through the guarded wrapper),
whose packets to the system resolver (a stub such as 127.0.0.53, or whatever ``/etc/resolv.conf`` names) leave
from C and never reach a patched Python method. The last test pins that a resolution inside a scope sends no Python
datagram, and the source test pins that no new Python-level datagram sender appears in ``src``.
"""

from __future__ import annotations

import re
import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

import src.ingest.airplane as ap
from src.ingest import clear_kill_switch
from src.ingest.ssrf_guard import BlockedConnectTarget, connect_scope

_ROOT = Path(__file__).resolve().parents[1]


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


@pytest.fixture
def udp_listener() -> Iterator[tuple[socket.socket, int]]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    srv.settimeout(0.5)
    try:
        yield srv, int(srv.getsockname()[1])
    finally:
        srv.close()


def _received(srv: socket.socket) -> bytes | None:
    try:
        return srv.recv(64)
    except TimeoutError:
        return None


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "2130706433", "1.1.1.1%.evil.example"])
def test_a_datagram_to_this_computer_inside_a_fetch_is_refused_and_never_sent(guard, udp_listener, host):
    srv, port = udp_listener
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with connect_scope(enabled=True, proxies=None) as scope:
            with pytest.raises(BlockedConnectTarget):
                sock.sendto(b"x", (host, port))
            with pytest.raises(BlockedConnectTarget):
                sock.sendto(b"x", 0, (host, port))
            if hasattr(sock, "sendmsg"):
                with pytest.raises(BlockedConnectTarget):
                    sock.sendmsg([b"x"], [], 0, (host, port))
        assert scope.refusals
    finally:
        sock.close()
    assert _received(srv) is None


def test_a_datagram_connect_inside_a_fetch_is_refused(guard, udp_listener):
    _, port = udp_listener
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with connect_scope(enabled=True, proxies=None), pytest.raises(BlockedConnectTarget):
            sock.connect(("127.0.0.1", port))
    finally:
        sock.close()


def test_a_datagram_to_a_public_literal_inside_a_fetch_reaches_the_real_call(guard):
    """The real ``sendto`` is swapped for a recorder (no packet leaves) and put back before the guard's teardown."""
    sent: list[object] = []
    saved = ap._orig_sendto
    ap._orig_sendto = lambda self, data, *args: sent.append(args[-1]) or len(data)  # type: ignore[assignment]
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with connect_scope(enabled=True, proxies=None) as scope:
            sock.sendto(b"x", ("93.184.216.34", 53))
        assert sent == [("93.184.216.34", 53)] and scope.refusals == []
    finally:
        ap._orig_sendto = saved  # type: ignore[assignment]
        sock.close()


def test_outside_a_fetch_a_datagram_to_this_computer_still_arrives(guard, udp_listener):
    srv, port = udp_listener
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.sendto(b"ok", ("127.0.0.1", port))
    finally:
        sock.close()
    assert _received(srv) == b"ok"


def test_a_datagram_from_another_thread_is_not_in_this_fetch(guard, udp_listener):
    srv, port = udp_listener
    errors: list[BaseException] = []

    def other() -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(b"other", ("127.0.0.1", port))
        except BaseException as exc:  # pragma: no cover - the failure being pinned
            errors.append(exc)
        finally:
            sock.close()

    with connect_scope(enabled=True, proxies=None):
        t = threading.Thread(target=other)
        t.start()
        t.join(5)
    assert errors == [] and _received(srv) == b"other"


def test_a_resolution_inside_a_fetch_sends_no_python_datagram(guard, monkeypatch):
    """Name lookups leave from libc, not through a patched Python method: resolving inside a scope never calls
    ``_datagram_rule``. ``localhost`` is answered from the hosts file, so no packet leaves this machine."""
    seen: list[object] = []
    real = ap._datagram_rule
    monkeypatch.setattr(ap, "_datagram_rule", lambda sock, address: seen.append(address) or real(sock, address))
    with connect_scope(enabled=True, proxies=None), pytest.raises(BlockedConnectTarget):
        socket.getaddrinfo("localhost", 80)  # answers loopback: the resolution check refuses it, as before
    assert seen == []


_DATAGRAM_SENDER = re.compile(
    r"\b(sendto|sendmsg|sock_sendto|create_datagram_endpoint|DatagramProtocol|SOCK_DGRAM)\b"
    r"|^\s*(import|from)\s+(dns|aiodns|pycares|dnslib|zeroconf|twisted\.names)\b"
    r"|import_module\(\s*['\"](dns|aiodns|pycares)",
    re.M,
)


def test_no_python_level_datagram_sender_exists_in_src():
    """R860: a Python-level sender to a resolver would have to be allowed as that exact address and port. There is
    none today; one added later fails here, so its address comes to review rather than being refused or let through.
    A text scan: a numeric socket type (``socket.socket(2, 2)``) or a sender in C (uvloop, which the app refuses as its
    event loop, R642) is not seen. ``airplane.py`` is the guard itself and is left out."""
    found = sorted(
        str(p.relative_to(_ROOT))
        for p in (_ROOT / "src").rglob("*.py")
        if p.name != "airplane.py" and _DATAGRAM_SENDER.search(p.read_text(encoding="utf-8"))
    )
    assert found == []
