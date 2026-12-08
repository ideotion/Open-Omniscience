"""One exact check that a text does not carry a proxy's address (row 829).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A status, a token or a row shown to the page must never carry the proxy the user set. The tests used to assert that the bare
port (``"9050" not in repr(status)``) was absent, and a random hex token beside it (``23905068ffc19d0f``) contained those four
digits: a red CI run with nothing leaked. A port is a number after a colon, so this looks for the forms an address actually takes
in text -- the whole URL, the ``host:port`` pair, the host alone and ``:port`` not followed by another letter or digit -- and
none of them can appear inside a hex token (no dots, no colons).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit


def proxy_address_leaks(text: str, *proxies: str) -> list[str]:
    """The forms of any of ``proxies`` found in ``text`` (empty when none is)."""
    found: list[str] = []
    for proxy in proxies:
        parts = urlsplit(proxy)
        host, port = parts.hostname, parts.port
        if proxy in text:
            found.append(proxy)
        if host and port and f"{host}:{port}" in text:
            found.append(f"{host}:{port}")
        if host and host in text:
            found.append(host)
        if port and re.search(rf":{port}(?![0-9A-Za-z])", text):
            found.append(f":{port}")
        # The port standing alone ({'port': 9050}, "port 9050"): digits inside a hex token have a letter or digit beside them.
        if port and re.search(rf"(?<![0-9A-Za-z]){port}(?![0-9A-Za-z])", text):
            found.append(str(port))
    return found


def assert_no_proxy_address(text: str, *proxies: str) -> None:
    leaks = proxy_address_leaks(text, *proxies)
    assert not leaks, f"never the proxy address: {leaks} in {text!r}"
