"""
What a proxy address must look like, and the secret one carries.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A proxy address can hold a password (``socks5h://user:password@host:port``). An address the network libraries cannot read
is quoted whole in their error, so :func:`problem` is asked before any of them sees it: at save, and again where a transport
is built, because an address can also come from an older version's settings or from the environment. :func:`secrets_of` names
what ``src.monitoring.secret_scrub`` takes out of every record the app writes, whatever shape the address has.

Pure and import-free (the standard library and urllib3's own parser): nothing here reads a setting, logs or raises, and no
answer quotes any part of the address.
"""

from __future__ import annotations

import re
from urllib.parse import unquote

SOCKS_SCHEMES = ("socks5", "socks5h", "socks4", "socks4a")
SCHEMES = (*SOCKS_SCHEMES, "http", "https")

#: One sentence for each problem, keyed by its code. Shown as they are by the API and by the page through its own translation
#: (each is a key of every locale file), so none has a placeholder and none quotes the address.
PROBLEMS = {
    "no_scheme": "The proxy address must start with its type, for example socks5h://127.0.0.1:9050.",
    "unknown_scheme": "The proxy address starts with a type this app cannot use. Use socks5h://, socks5://, socks4a://, socks4://, http:// or https://.",
    "bad_port": "The port in the proxy address must be a number from 1 to 65535.",
    "unreadable": "The proxy address cannot be read. Check it for typing errors. In a user name or password, write special characters as percent codes, for example %40 for @ and %2F for /.",
}

_PORT = re.compile(r":([^:\]]*)\Z")


def problem(address: str | None) -> str | None:
    """The code in :data:`PROBLEMS` of what keeps ``address`` from being used, or ``None`` when it can be (or is empty: whether one
    is needed is the caller's question). Never raises."""
    if not address:
        return None
    try:
        scheme, sep, rest = address.partition("://")
        if not sep or not scheme or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*", scheme):
            return "no_scheme"
        if scheme.lower() not in SCHEMES:
            return "unknown_scheme"
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in address) or "\\" in rest:
            return "unreadable"
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        if "@" in rest[len(authority):]:  # a password with "/", "?" or "#" in it: the parsers would take a piece of it for the host
            return "unreadable"
        host_port = authority.rpartition("@")[2]
        port = _PORT.search(host_port)
        if port and port[1] and not (re.fullmatch(r"[0-9]{1,5}", port[1]) and 1 <= int(port[1]) <= 65535):
            return "bad_port"
        from urllib3.util import parse_url

        if not (host_port and parse_url(address).host):
            return "unreadable"
        return None
    except Exception:  # noqa: BLE001 - the parser's own refusal quotes the address: only that it cannot be read leaves here
        return "unreadable"


def problem_text(address: str | None) -> str | None:
    """The sentence of :func:`problem`, or ``None``."""
    code = problem(address)
    return PROBLEMS[code] if code else None


def secrets_of(address: str | None) -> tuple[str, ...]:
    """The password ``address`` carries, as typed and with its percent codes read; both empty-free, and read from the LAST ``@`` so a
    password with ``@``, ``/`` or ``#`` in it is taken whole. A user name with no password beside it counts as one when it is long
    enough to be a token. Never raises."""
    try:
        text = address or ""
        rest = text.partition("://")[2] or text
        userinfo, at, _host = rest.rpartition("@")
        if not at:
            return ()
        user, colon, password = userinfo.partition(":")
        secret = password if colon else (user if len(user) >= 12 else "")
        # A library that stops at the first "/", "?" or "#" quotes the piece before it, so the pieces count too.
        pieces = [secret, unquote(secret), *re.split(r"[/?#@]", secret)]
        return tuple(dict.fromkeys(p for p in pieces if p))
    except Exception:  # noqa: BLE001
        return ()
