"""
What a proxy address must look like, and the secret one carries.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A proxy address can hold a password (``socks5h://user:password@host:port``). :func:`problem` is asked at save, and again where a
transport is built, because an address can also come from an older version's settings or from the environment. :func:`secrets_of`
names what ``src.monitoring.secret_scrub`` takes out of every record the app writes, whatever shape the address has.

Pure, and the standard library's text functions only: nothing here reads a setting, logs or raises, and no
answer quotes any part of the address.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from urllib.parse import unquote, urlsplit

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

#: A user name this long is taken for a key: some proxies are used with one and no password, or any password.
_KEY_CHARS = 12
#: Where a piece of an address that cannot be used ends.
_PIECES = re.compile(r"[/?#@:\\\x00-\x20\x7f]")
#: Pieces that are never a password when the address holds no ``@``: a mistyped address must not take these out of every record.
_PLAIN_WORDS = frozenset({*SCHEMES, "localhost", "proxy", "port"})
_PORT = re.compile(r":([^:\]]*)\Z")
#: A host as an address may write it: letters of any script, digits, dots, hyphens and underscores, or an IPv6 address in brackets.
_HOST = re.compile(r"[\w.-]+|\[[0-9A-Fa-f:.]+(?:%[\w.%-]+)?\]")


def _is_port(text: str) -> bool:
    return re.fullmatch(r"[0-9]{1,5}", text) is not None and 1 <= int(text) <= 65535


def _is_plain(piece: str) -> bool:
    return piece.lower() in _PLAIN_WORDS or re.fullmatch(r"[0-9.]*", piece) is not None and piece.count(".") == 3


def problem(address: str | None) -> str | None:
    """The code in :data:`PROBLEMS` of what keeps ``address`` from being used, or ``None`` when it can be (or is empty: whether one
    is needed is the caller's question). Never raises."""
    if not address:
        return None
    try:
        scheme, sep, rest = address.partition("://")
        if not sep or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*", scheme):
            return "no_scheme"
        if scheme.lower() not in SCHEMES:
            return "unknown_scheme"
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in address) or "\\" in rest or "://" in rest:
            return "unreadable"
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        if "@" in rest[len(authority):]:  # these characters must be percent codes in a user name or password
            return "unreadable"
        userinfo, _at, host_port = authority.rpartition("@")
        port = _PORT.search(host_port)
        if port and port[1] and not _is_port(port[1]):
            return "bad_port"
        host = host_port[: port.start()] if port else host_port
        if not _HOST.fullmatch("".join(c for c in host if not unicodedata.category(c).startswith("M"))):  # vowel signs and the like
            return "unreadable"
        if not host.startswith("["):
            host.rstrip(".").encode("idna")  # raises for a name no resolver takes
            if not unicodedata.is_normalized("NFC", host):
                return "unreadable"
        # What the libraries do with it later, done here first: each raises when it could not.
        if not urlsplit(address).hostname:
            return "unreadable"
        unquote(userinfo).encode("latin-1")
        return None
    except Exception:  # noqa: BLE001 - only that it cannot be read leaves here
        return "unreadable"


def problem_text(address: str | None) -> str | None:
    """The sentence of :func:`problem`, or ``None``."""
    code = problem(address)
    return PROBLEMS[code] if code else None


def pool_problem(addresses: Iterable[str]) -> str | None:
    """The sentence of the first address of a pool that has one, or ``None``."""
    return next((why for why in map(problem_text, addresses) if why), None)


def secrets_of(address: str | None) -> tuple[str, ...]:
    """What ``address`` carries that no record may keep: the password, as typed and with its percent codes read, taken up to the LAST
    ``@``, and a user name long enough to be a key. For an address that cannot be used, where the password starts and ends is not
    certain, so its pieces count too, in lower case as well. Never raises."""
    try:
        text = address or ""
        rest = text.partition("://")[2] or text
        userinfo, at, host = rest.rpartition("@")
        found: list[str] = []
        if at:
            user, colon, password = userinfo.partition(":")
            found = [password, unquote(password)] if colon else []
            if len(user) >= _KEY_CHARS:
                found += [user, unquote(user)]
        if (at or ":" in rest) and problem(address):
            carried = userinfo if at else rest
            first, *others = _PIECES.split(carried)
            if not carried.startswith(f"{first}:"):  # else it is the user name, or the host when there is no "@"
                others.append(first)
            if at:  # host:port@name:password
                others += [p for p in _PIECES.split(host)[1:] if not _is_plain(p)]
            else:
                others = [p for p in others if not _is_plain(p)]
            found += [p for piece in others for p in (piece, unquote(piece), piece.lower()) if not _is_port(p)]
        return tuple(dict.fromkeys(p for p in found if p))
    except Exception:  # noqa: BLE001
        return ()
