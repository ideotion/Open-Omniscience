"""
Fetcher factory honouring the safety fetch-mode (transparent vs protected).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The single place that builds an :class:`~src.ingest.EthicalFetcher` from the user's safety
settings, so every ingest path (single URL, feeds, crawl, markets, law) goes through the
*same* protected/transparent decision. Protected mode routes through the user's proxy and
sends a generic User-Agent (a guarded session keeps the caller's own agent for Wikimedia's hosts
only, R657: :data:`DESCRIPTIVE_AGENT_HOSTS`); the robots/rate-limit/SSRF guards are unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

import requests
from urllib3.util import parse_url

from src.ingest import (
    DEFAULT_USER_AGENT,
    BlockedTarget,
    EthicalFetcher,
    NoSavedLoginSession,
    _register_fetcher_session,
    kill_switch_active,
)
from src.ingest.fetch_verdict import KILL_SWITCH_REFUSAL
from src.ingest.ssrf_guard import (
    BlockedConnectTarget,
    connect_scope,
    names_at_proxy,
    refuse_local_through_proxy,
)
from src.monitoring.secret_scrub import record_text
from src.safety import proxy_address
from src.safety.settings import GENERIC_USER_AGENT, SafetySettings, load_settings
from src.safety.transport_watch import TransportStopped, TransportWatch, current_run  # noqa: F401 - TransportStopped re-exported for the downloads

# The SOCKS proxy schemes requests[socks]/PySocks understand. Shared by the
# stream-isolation helper below and the C10 (2026-07-24 throughput brief)
# operator-run proxy POOL -- both need "is this actually a SOCKS proxy".
SOCKS_SCHEMES = proxy_address.SOCKS_SCHEMES


def is_socks_proxy(proxy_url: str | None) -> bool:
    """PURE scheme check, no I/O. True for socks5/socks5h/socks4/socks4a."""
    if not proxy_url or "://" not in proxy_url:
        return False
    return proxy_url.split("://", 1)[0].lower() in SOCKS_SCHEMES


class NetworkBlocked(RuntimeError):
    """Raised by a guarded session when the global kill switch is engaged.

    Distinct, named, and honest: the operator turned the network off, so a new
    outbound request refuses rather than silently slipping past the switch.
    """


class TransportUnavailable(requests.exceptions.ConnectionError):
    """Protected fetch mode is on and no usable proxy is configured, so the request is
    refused instead of being sent directly.

    A ``ConnectionError`` on purpose. Every caller already handles "the proxy did not
    answer": the wiki stream backs off and retries, a download pauses, a fetch records a
    transport error, and none of them falls back to a direct connection. This is the same
    situation one step earlier, so it takes the same road, with a message that names it.
    It is NOT a ``NetworkBlocked``: that is the operator's own airplane switch, and a
    caller that reported this as airplane mode would name the wrong cause.
    """


#: The refusal when protected mode has nothing to route through. ``save_settings``
#: refuses to store that state, but ``OO_FETCH_MODE=protected`` with no proxy variable,
#: or a hand-edited settings file, still reaches it, and it must never mean "direct".
NO_PROXY_REFUSAL = (
    "protected fetch mode is on but no proxy is configured, so this request was refused "
    "instead of being sent directly (a lane never downgrades Tor -> clearnet)"
)
#: How the refusal of a proxy address that cannot be used begins; the reason (``proxy_address.PROBLEMS``) follows. No address is quoted.
BAD_PROXY_REFUSAL = (
    "protected fetch mode is on but the proxy address cannot be used, so this request was refused "
    "instead of being sent directly."
)


#: The refusal when the stored transport choice could not be READ (a locked, damaged or vanished store): the user's setting is
#: unknown, not absent, so nothing is sent until it reads again. Not "no proxy is configured": the store is the problem.
READ_FAILED_REFUSAL = (
    "the stored safety settings could not be read, so this request was refused instead of being sent directly "
    "(nothing leaves until they can be read again)"
)


class RedirectRefused(requests.exceptions.RequestException):
    """A request, or one hop of a redirect chain, aimed somewhere a session with a host list may not go.

    A ``RequestException`` so every caller that already handles "this request failed" handles it, and NOT a ``ConnectionError``: nothing
    was sent, and a retry sends the same refused request again. ``reason`` is one of the fixed sentences below, never the URL or the
    host: the address comes from a server's ``Location`` header (the text of whoever answered), so it is not echoed into a log line,
    a record or a message."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"request refused: {reason}")
        self.reason = reason


#: What a fetch through a guarded session raises when it fails for a reason of its own (as opposed to a refusal): a ``requests`` failure
#: (a server error, a dropped connection, a timeout, a redirect loop) or the ``ValueError`` that ``requests`` and urllib3 raise for an
#: address or a ``Location`` they cannot read. The refusals (:class:`RedirectRefused`, :class:`TransportUnavailable`, :class:`NetworkBlocked`)
#: are named before this tuple wherever it is caught.
FETCH_FAILURES: tuple[type[BaseException], ...] = (requests.exceptions.RequestException, ValueError)


def failure_words(exc: BaseException) -> str:
    """The only words of a failed fetch that may reach a response, a log line or a record: ``HTTP <status>`` for an HTTP error answer,
    otherwise the exception's CLASS NAME, never its text. The text of a ``requests`` failure quotes the address it was fetching, query
    included, and a signed storage URL carries its signature there."""
    response = getattr(exc, "response", None) if isinstance(exc, requests.exceptions.HTTPError) else None
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        return f"HTTP {status}"
    return type(exc).__name__


def _listable(entry: str) -> bool:
    """Whether ``entry`` is a host name or a leading-dot suffix a list may hold: lower-case ASCII labels (letters, digits, hyphens
    inside a label), at least two of them (a single label is a whole TLD, or no domain at all), no empty label (so no trailing dot and
    no double dot) and a last label that is not all digits (an address is not a name). It does NOT consult the public suffix list, so
    ``.co.uk`` passes: the lists are constants a reader approves, not input."""
    body = entry[1:] if entry.startswith(".") else entry
    labels = body.split(".")
    return (
        entry == entry.lower()
        and len(labels) >= 2
        and not labels[-1].isdigit()
        and all(
            label and not label.startswith("-") and not label.endswith("-") and all(c.isascii() and (c.isalnum() or c == "-") for c in label)
            for label in labels
        )
    )


def _checked_hosts(allowed: Iterable[str] | None) -> tuple[str, ...] | None:
    """A host list as the session stores it, or ``None`` for no policy. Each entry is a host (``ores.wikimedia.org``) or a leading-dot
    suffix (``.wikipedia.org``: any host UNDER it, never the bare domain). A malformed entry is a programming error and raises
    (:func:`_listable`), as does an empty list, which would refuse every request (say ``None`` for a session that follows no list), and a
    bare string, which would otherwise be read as one entry per character."""
    if allowed is None:
        return None
    if isinstance(allowed, str):
        raise TypeError("a host list is a sequence of hosts, not one string")
    hosts = tuple(allowed)
    if not hosts:
        raise ValueError("an empty host list would refuse every request; pass None for a session with no list")
    for entry in hosts:
        if not _listable(entry):
            raise ValueError(f"not a host or a leading-dot suffix: {entry!r}")
    return hosts


def _host_listed(host: str, allowed: tuple[str, ...]) -> bool:
    for entry in allowed:
        if entry.startswith("."):
            if host.endswith(entry) and len(host) > len(entry):  # any host UNDER the domain: not the domain, not an empty label
                return True
        elif host == entry:
            return True
    return False


def refuse_unlisted_host(url: str, allowed: tuple[str, ...]) -> None:
    """Raise :class:`RedirectRefused` unless ``url`` is an https URL to a listed host, on port 443, with no user name.

    The URL is read BOTH ways it can be read, and each reading has to pass: by ``urllib3`` (``parse_url``) and by ``urlparse``.
    ``requests`` 2.32.2 and later makes the connection to the host ``urlparse`` reads (``adapters._urllib3_request_context``) and the
    older releases ``pyproject`` still allows to the one ``urllib3`` reads, so a list compared with only one of them would be a list
    for whichever client version it was written against. ``EthicalFetcher._refuse_parser_mismatch`` runs first and refuses outright a
    URL the two read differently (a backslash or whitespace in the authority, a ``%`` in the host, two readings of one name), which
    also names the cause. The scheme, user-information, port and host comparisons below do not rely on that call staying in place; the
    refusals of a ``%`` in the host and of a host that cannot be IDNA-encoded do, and exist only there. A user name or password, a port other
    than 443 and a scheme other than https are refused too: no endpoint a session with a list talks to redirects there, so a hop that
    does is not one of its own. ``allowed`` holds hosts and leading-dot suffixes (:func:`_checked_hosts`)."""
    try:
        EthicalFetcher._refuse_parser_mismatch(url)
    except BlockedTarget as exc:
        raise RedirectRefused(str(exc)) from None  # a fixed sentence of that function, never the URL
    by_urllib3 = parse_url(url)
    try:
        by_urlparse = urlparse(url)
        urlparse_host, urlparse_port = by_urlparse.hostname or "", by_urlparse.port
    except ValueError:
        raise RedirectRefused("the URL cannot be read") from None
    if (by_urllib3.scheme or "").lower() != "https" or by_urlparse.scheme.lower() != "https":
        raise RedirectRefused("the scheme is not https")
    if by_urllib3.auth or "@" in by_urlparse.netloc:
        raise RedirectRefused("the URL carries a user name or a password")
    if by_urllib3.port not in (None, 443) or urlparse_port not in (None, 443):
        raise RedirectRefused("the URL names a port other than 443")
    # Both readings are lower-case already (urllib3 lower-cases; urlparse's ``hostname`` does too).
    if not (_host_listed(by_urllib3.host or "", allowed) and _host_listed(urlparse_host, allowed)):
        raise RedirectRefused("the host is not one this client talks to")


def _checked_path_prefixes(prefixes: Iterable[str] | None) -> tuple[str, ...] | None:
    """A path-prefix list as the session stores it, or ``None`` for no policy. Each entry is an absolute directory path that starts and
    ends with ``/`` and carries no ``%``, backslash, empty segment or dot segment: a malformed entry is a programming error and raises,
    as does an empty list (it would refuse every request) and a bare string (it would be read as one entry per character)."""
    if prefixes is None:
        return None
    if isinstance(prefixes, str):
        raise TypeError("a path-prefix list is a sequence of paths, not one string")
    out = tuple(prefixes)
    if not out:
        raise ValueError("an empty path-prefix list would refuse every request; pass None for a session with no list")
    for entry in out:
        segments = entry.split("/")[1:-1]
        if (
            not entry.startswith("/")
            or not entry.endswith("/")
            or "%" in entry
            or "\\" in entry
            or any(seg in ("", ".", "..") for seg in segments)
        ):
            raise ValueError(f"not an absolute directory path: {entry!r}")
    return out


def refuse_unlisted_path(url: str, prefixes: tuple[str, ...]) -> None:
    """Raise :class:`RedirectRefused` unless the path of ``url`` lies under one of ``prefixes`` (:func:`_checked_path_prefixes`).

    A host list cannot tell one repository of a multi-tenant host from another (``raw.githubusercontent.com`` serves every GitHub
    repository), so a client of such a host also lists the directories it talks to. The path is read BOTH ways, as in
    :func:`refuse_unlisted_host`: by ``urllib3`` (which resolves dot segments) and by ``urlparse`` (which does not), and each reading has to
    lie under a listed prefix. A ``%`` in the path is refused outright, because a percent-encoded dot or slash is read differently
    by the server than by either parser, and a backslash for the same reason; no endpoint a session with a list talks to needs either.
    Only the path is compared: the query and the fragment are the caller's. Call it after :func:`refuse_unlisted_host`, which owns the
    scheme, authority and port."""
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise RedirectRefused("the URL carries a control character or a space")  # urllib3 encodes one, and its dot-segment removal can then hide a ``..``
    by_urllib3 = parse_url(url).path or ""
    try:
        by_urlparse = urlparse(url).path
    except ValueError:
        raise RedirectRefused("the URL cannot be read") from None
    for path in (by_urllib3, by_urlparse):
        if "%" in path or "\\" in path:
            raise RedirectRefused("the path carries an escape or a backslash")
        if not any(path.startswith(prefix) for prefix in prefixes):
            raise RedirectRefused("the path is not one this client talks to")


#: R657: in protected mode a guarded session sends :data:`GENERIC_USER_AGENT` to every host except these, which keep the caller's
#: own descriptive agent: the Wikimedia hosts the app's Wikipedia, Wikidata and dump features call, whose User-Agent policy asks API
#: clients to name themselves (a browser-like agent may be throttled or refused there). Entries follow :func:`_checked_hosts`: a host,
#: or a leading-dot suffix for any host under a domain (``.wikipedia.org``: every language edition, never the bare portal). Each one is
#: a host a client names: ``.wikipedia.org`` and the bare ``wikimedia.org`` (pageviews) and ``stream.wikimedia.org`` are
#: ``src.wiki.client.WIKI_SESSION_HOSTS``; ``ores.wikimedia.org`` is ``src.wiki.ores.ORES_HOSTS``; ``dumps.wikimedia.org`` is the
#: dumps' own host; ``www.wikidata.org`` and ``query.wikidata.org`` are the Wikidata API and query service. No other host under
#: ``wikimedia.org`` or ``wikidata.org`` is on it, so a redirect to one of Wikimedia's other or third-party-hosted names gets the
#: generic agent.
DESCRIPTIVE_AGENT_HOSTS: tuple[str, ...] = (
    ".wikipedia.org",
    "www.wikidata.org",
    "query.wikidata.org",
    "wikimedia.org",
    "dumps.wikimedia.org",
    "stream.wikimedia.org",
    "ores.wikimedia.org",
)


def keeps_descriptive_agent(url: str) -> bool:
    """True when a protected-mode request to ``url`` keeps the caller's descriptive User-Agent (R657).

    The URL is read both ways ``requests`` and urllib3 read it (``urlparse`` and ``parse_url``), and BOTH readings must be https to a
    host on :data:`DESCRIPTIVE_AGENT_HOSTS`: a URL the two read differently gets the generic agent, and so does plain http, where the
    agent would cross the proxy's exit in clear text. Never raises.
    """
    try:
        by_urlparse, by_urllib3 = urlparse(url), parse_url(url)
        readings = ((by_urlparse.scheme, by_urlparse.hostname), (by_urllib3.scheme, by_urllib3.host))
    except Exception:  # noqa: BLE001 - an unreadable URL gets the generic agent
        return False
    for scheme, host in readings:
        h = (host or "").strip().rstrip(".").lower()
        if (scheme or "").lower() != "https" or not h or not _host_listed(h, DESCRIPTIVE_AGENT_HOSTS):
            return False
    return True


class ConnectTargetRefused(requests.exceptions.RequestException):
    """A guarded session's socket was about to reach a non-public address (the connect-time SSRF guard, ``src.ingest.ssrf_guard``).

    A ``RequestException`` so every caller that already handles "this request failed" handles it, and NOT a ``ConnectionError``: nothing
    reached the target, and a retry would ask again for the same refused address (the ``RedirectRefused`` reasoning). A caller that
    retries every exception (the wiki stream, with a capped backoff) still retries it, and is refused again each time. The text is the
    guard's own sentence (the address and port refused), written through ``record_text``.
    """


def _proxy_used(url: str, proxies: object) -> dict[str, str] | None:
    """The one proxy ``requests`` sends a request for ``url`` through, as a mapping for ``connect_scope``, or ``None`` when it goes direct.

    ``requests.utils.select_proxy`` is what the adapter itself calls to choose it, so the guard allows exactly the endpoint the socket
    is meant to reach. The whole mapping was the first version (the two security reads of 2026-11-14): with ``trust_env`` on, it holds
    every ``*_proxy`` variable of the environment, so an unrelated ``ftp_proxy`` or ``npm_config_proxy`` naming a host, or an
    ``HTTPS_PROXY`` naming one while the request was plain ``http`` and went direct, stood the guard down for a request no proxy
    carried; and a loopback proxy for the OTHER scheme let a direct request reach that proxy's port. Never raises: a mapping it cannot
    read gives ``None``, which allows no endpoint (fail-closed: a proxied request refused, never a direct one let through).
    """
    if not isinstance(proxies, dict) or not proxies:
        return None
    try:
        chosen = requests.utils.select_proxy(url, proxies)
    except Exception:  # noqa: BLE001 - an unreadable URL or mapping allows nothing
        return None
    return {"selected": chosen} if chosen else None


class GuardedSession(NoSavedLoginSession):
    """A ``requests.Session`` (one that sends no saved login, row 1534) that consults the global kill switch on EVERY verb.

    The non-EthicalFetcher network paths (Wikipedia dumps, the MediaWiki API
    client, ORES, the gated DuckDuckGo discovery) historically built their own
    bare ``requests`` sessions, so airplane-mode did NOT stop them and the
    in-app proxy was NOT applied (a transport leak: Tor set only in-app meant
    dumps egressed clearnet). Routing them through this one factory closes both
    gaps by construction -- the check sits in ``request()``, which every
    ``get``/``post``/``head`` funnels through, so it cannot be forgotten.
    """

    #: The egress-window purpose this session is allowed to ride, or ``None``.
    #:
    #: OPT-IN, and per-session by construction: a session built without naming a
    #: purpose keeps the OLD, absolute refusal, so an open window can never widen
    #: the dumps / wiki / ORES / DuckDuckGo sessions by accident. Only the two
    #: call sites that ARE the AI install (the Ollama installer's resolve + fetch)
    #: pass one.
    egress_purpose: str | None = None

    def __init__(self) -> None:
        super().__init__()
        # A Stop closes this session's pooled keep-alive connections, as it does an EthicalFetcher's (R638): none is left idle.
        _register_fetcher_session(self)

    #: The operator's SOCKS pool, when protected mode uses one (C10). Each request's host
    #: is sharded onto ONE member at send time -- the mapping ``EthicalFetcher`` uses, so a
    #: host reaches the same endpoint whichever of the two paths fetches it.
    proxy_pool: tuple[str, ...] = ()
    #: The caller's stream-isolation token, layered on the sharded member per request.
    isolation_token: str | None = None
    #: The single proxy (isolation already layered on) when protected mode uses one.
    transport_proxy: str | None = None
    #: Set when protected mode has no usable proxy: every request is refused with it.
    transport_refusal: str | None = None
    #: In protected mode, the caller's own descriptive User-Agent; ``None`` in transparent mode. :meth:`send` sends it only to a host
    #: :func:`keeps_descriptive_agent` names and :data:`GENERIC_USER_AGENT` to any other, on the first request and on every redirect
    #: hop, whatever User-Agent the request carried (R657).
    protected_agent: str | None = None
    #: The hosts this session may talk to (:func:`_checked_hosts`), or ``None`` for no list, which is every session built without
    #: one. Checked in :meth:`send`, the method ``requests`` itself calls for the first request AND for each redirect hop
    #: (``resolve_redirects`` calls ``self.send``, not ``self.request``), so a hop to another host is refused before it is sent.
    #: (:meth:`request`'s own checks run once, on the first URL: ``requests`` carries the per-request proxy mapping onto each hop, and
    #: the airplane socket guard stands under both, but nothing there looks at WHERE a hop goes.)
    allowed_hosts: tuple[str, ...] | None = None
    #: The directories on those hosts this session may talk to (:func:`_checked_path_prefixes`), or ``None`` for no list. Checked in
    #: :meth:`send` beside ``allowed_hosts`` and for the same reason: a redirect hop to another directory is refused before it is sent.
    allowed_path_prefixes: tuple[str, ...] | None = None
    #: The transport this session was built on, and whether it must stop now (R768, R769): checked before every request, every
    #: redirect hop and every chunk of every body, so a download that started direct does not go on direct once protected mode is
    #: switched on, and nothing goes on once the settings cannot be read. ``None`` on a session built without a snapshot.
    transport_watch: TransportWatch | None = None

    def rebuild_proxies(self, prepared_request, proxies):
        """The library's, called for each redirect hop: its ``Proxy-Authorization`` header stays only where an HTTP proxy reads it."""
        rebuilt = super().rebuild_proxies(prepared_request, proxies)
        used = requests.utils.select_proxy(prepared_request.url, rebuilt) or ""
        if not used.lower().startswith(("http://", "https://")):
            prepared_request.headers.pop("Proxy-Authorization", None)
        return rebuilt

    def request(self, method, url, *args, **kwargs) -> requests.Response:  # type: ignore[override]
        # NOTE for anyone writing a test here: this reads the MODULE-LEVEL
        # ``kill_switch_active`` imported at the top of this file, while
        # ``egress_permitted`` re-imports it from ``src.ingest`` per call. Both
        # read the same Event in production, so they never disagree -- but
        # monkeypatching only THIS module's binding to fake airplane mode makes
        # the two disagree, and the refusal below silently stops being tested.
        # Engage the real switch (``activate_kill_switch()``) instead.
        if kill_switch_active():
            from src.ingest.egress_window import egress_permitted, socket_exemption

            if not egress_permitted(self.egress_purpose):
                raise NetworkBlocked(KILL_SWITCH_REFUSAL)
            # The kill switch is engaged and a live window covers this session's
            # purpose, so THIS request is the consented egress -- and it is the
            # only thing the socket-level airplane backstop should stand aside
            # for. Lifting it HERE rather than at the call sites is what makes the
            # two gates impossible to hold apart: a session cannot opt into the
            # app-level exemption and forget the socket one, or vice versa, and no
            # other thread is affected for even an instant.
            with socket_exemption():
                return self._send(method, url, *args, **kwargs)
        return self._send(method, url, *args, **kwargs)

    def _watches(self) -> tuple[TransportWatch, ...]:
        """The watches a request through this session answers to: the session's own, and (R772(a)) the run of the CALLER.

        A long-lived session (``following_session``) is shared: the Wikipedia lane's stream and drain, a click that tracks a page
        and the walk all use the one session of ``session/wiki``. Its own watch says only whether the session must be rebuilt; the
        caller's run says whether THIS activity may go on, so a lane approved over one transport stops at its next request after
        the transport changed, even through a session rebuilt under the new one."""
        own = self.transport_watch
        run = current_run()
        if run is None or run is own:
            return (own,) if own is not None else ()
        return (own, run) if own is not None else (run,)

    def send(self, request, **kwargs) -> requests.Response:  # type: ignore[override]
        for watch in self._watches():
            watch.check()  # every redirect hop too: ``requests`` sends each through here
        if self.allowed_hosts is not None:
            refuse_unlisted_host(request.url or "", self.allowed_hosts)
        if self.allowed_path_prefixes is not None:
            refuse_unlisted_path(request.url or "", self.allowed_path_prefixes)
        if self.protected_agent is not None:
            request.headers["User-Agent"] = (
                self.protected_agent if keeps_descriptive_agent(request.url or "") else GENERIC_USER_AGENT
            )
        # The connect-time SSRF guard (NET-01), which until 2026-11-14 only the EthicalFetcher entered (OPEN_QUEUE 2026-09-17, finding
        # (1)): every address a lookup ANSWERS with and every address a socket is HANDED, on this thread for this request, must be
        # public, so a name resolving to 127.0.0.1, a LAN address or 169.254.169.254 is refused before a byte is sent. Here and not in
        # ``request``: ``requests`` calls ``send`` for the first request AND for every redirect hop (``resolve_redirects``), each hop
        # in its own scope, and ``kwargs["proxies"]`` is the mapping that request is actually sent through (the environment already
        # merged in, and rebuilt per hop), so a loopback proxy is allowed by its exact address and port and nothing else on the
        # machine is; only the ONE proxy this request goes through counts (``_proxy_used``). ``OO_SSRF_CONNECT_GUARD=0`` stands it down, the EthicalFetcher's flag. Installed on every request, as
        # ``_guarded_redirect_get`` does it (an ``if installed: return``), so a test that restored the real socket calls cannot
        # leave the guard silently absent.
        from src.ingest.airplane import ensure_connect_guard_installed

        ensure_connect_guard_installed()
        try:
            if self.proxy_pool or self.transport_proxy:
                # Protected mode: the proxy looks the name up, so the host's TEXT is what can be refused here (row 1327).
                refuse_local_through_proxy(urlparse(request.url or "").hostname or "")
            with connect_scope(enabled=True, proxies=_proxy_used(request.url or "", kwargs.get("proxies")), prechecked=False):
                return super().send(request, **kwargs)
        except BlockedConnectTarget as exc:
            raise ConnectTargetRefused(record_text(exc, typed=False)) from None

    def _send(self, method, url, *args, **kwargs) -> requests.Response:
        """The transport decision, taken AFTER the kill switch: airplane mode is the
        operator's own switch and is named as that, whatever the transport would have been.
        """
        if self.transport_refusal is not None:
            raise TransportUnavailable(self.transport_refusal)
        # EXPLICIT, PER REQUEST, never only ``self.proxies``: requests folds the
        # ``HTTP(S)_PROXY`` / ``ALL_PROXY`` environment into the REQUEST's mapping and
        # lets that win over the session's (``Session.merge_environment_settings``), so a
        # system proxy variable silently replaced the operator's Tor proxy on every
        # session this module built. A per-request mapping is merged the other way: the
        # environment only fills keys it lacks. ``proxies={}`` counts as absent.
        if not kwargs.get("proxies"):
            if self.proxy_pool:
                kwargs["proxies"] = _pool_proxies(url, self.proxy_pool, self.isolation_token)
            elif self.transport_proxy:
                kwargs["proxies"] = {"http": self.transport_proxy, "https": self.transport_proxy}
        watches = self._watches()
        if not watches:
            return super().request(method, url, *args, **kwargs)
        for watch in watches:
            watch.check()
        # R768: the body is read through the watch, chunk by chunk, whether or not the caller streams: a caller that did not ask
        # for a stream gets the whole body read here, as ``requests`` would have read it, but stopped at the first chunk after
        # the transport changed rather than after the last.
        wanted_stream = bool(kwargs.get("stream"))
        kwargs["stream"] = True
        resp = super().request(method, url, *args, **kwargs)
        for watch in watches:
            _read_through_watch(resp, watch)
        if not wanted_stream:
            try:
                resp.content  # noqa: B018 - reads the body now, through the watch
            except BaseException:
                resp.close()
                raise
        return resp


def _read_through_watch(resp: requests.Response, watch: TransportWatch) -> None:
    """Make every read of ``resp``'s body go through ``watch`` (``content``, ``text`` and ``json`` read through ``iter_content``)."""
    if not isinstance(resp, requests.Response):
        return
    chunks = resp.iter_content

    def iter_content(*args, **kwargs):
        for chunk in chunks(*args, **kwargs):
            watch.check()
            yield chunk

    resp.iter_content = iter_content  # type: ignore[method-assign]


#: A token at most this long, made only of ``[A-Za-z0-9_.-]``, is its own SOCKS credential, as written (a host key, ``dl-1``).
_ISOLATION_AS_WRITTEN_MAX = 32
#: The key that names every other token (queue item 50(a)): made once per process, held only in memory, never written, logged
#: or derived from anything, so a credential cannot be checked against a guessed URL by whoever sees the SOCKS handshake.
_ISOLATION_KEY = secrets.token_bytes(32)


def _isolation_credential(token: str) -> str:
    """The SOCKS username (and password) that names ``token``'s Tor circuit: distinct tokens, distinct credentials.

    A short token made only of ``[A-Za-z0-9_.-]`` is used as written, as before: a host key (which the proxy is told
    anyway: in protected mode it looks the name up, row 1327), or a fixed
    label such as ``dl-1``. Any other token (a URL, a segment's ``url#seg-a-b``, a host key with a port or
    an IPv6 bracket, a Unicode name, anything longer than 32 characters) is named by ``oo.`` and the first 32 hex digits of an
    HMAC-SHA256 of the WHOLE token under :data:`_ISOLATION_KEY`: 128 bits, and 35 characters, so it can never equal an
    as-written credential. Keyed, because a plain digest of a URL would let whoever reads the SOCKS handshake (a pool member
    off loopback, a Tor control-port client) confirm a guessed search term or item id by hashing the guess. So the same
    token gets the same credential for the life of the process, and another one after a restart.

    Until queue item 50(a) every token was stripped to those characters and cut at 32, so tokens that agreed on their first 32
    kept characters shared one credential, and so one circuit: every Wikidata lookup (``https://www.wikidata.org/w/api.php?...``
    keeps ``httpswww.wikidata.orgwapi.phpact`` whatever it asks), every segment of one download and the three dump kinds of one
    wiki, against the claims of their callers that each rides its own. A name with no kept character read ``oo``, one shared
    credential.
    """
    if len(token) <= _ISOLATION_AS_WRITTEN_MAX and re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        return token
    return "oo." + hmac.new(_ISOLATION_KEY, token.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:32]


def _with_stream_isolation(proxy_url: str, token: str | None) -> str:
    """For a SOCKS proxy, inject a per-stream username/password so Tor's
    ``IsolateSOCKSAuth`` (on by default) builds a SEPARATE circuit per token.

    Parallel downloads to the SAME host (e.g. several Wikipedia dumps) would
    otherwise share one Tor circuit and gain nothing; distinct SOCKS auth gives
    each its own circuit, so aggregate throughput actually multiplies over Tor.
    Distinct tokens get distinct credentials (:func:`_isolation_credential`).
    No-op for non-SOCKS proxies and when the caller already set credentials.
    """
    if not token or "://" not in proxy_url:
        return proxy_url
    scheme, rest = proxy_url.split("://", 1)
    if not is_socks_proxy(proxy_url):
        return proxy_url
    if "@" in rest:  # caller already chose credentials -- respect them
        return proxy_url
    safe = _isolation_credential(token)
    return f"{scheme}://{safe}:{safe}@{rest}"


# --------------------------------------------------------------------------- #
# C10 (2026-07-24 throughput brief, §6b): an OPERATOR-RUN pool of SOCKS
# endpoints (e.g. several independent Tor instances on different ports/
# bridges) -- raising collect_parallelism (C9) without this hits the
# single-Tor-client ceiling first, since one Tor process serves every circuit
# regardless of how many worker threads request one. The app NEVER spawns or
# manages these processes; it only shards HOSTS across a list the operator
# already runs and trusts. "All-Tor or refused" -- never a downgrade: a single
# non-SOCKS entry would silently drop whichever hosts happen to shard onto it
# straight to clearnet, so the WHOLE pool is refused rather than partially
# honoured.
# --------------------------------------------------------------------------- #


def validate_socks_pool(proxies: list[str]) -> None:
    """Raise ``ValueError`` naming by its place the first entry that is not SOCKS or cannot be used -- never silently
    drop or partially apply a pool with a bad member (transport honesty). The entry itself is
    never quoted: it can hold a password."""
    for n, p in enumerate(proxies, 1):
        why = proxy_address.problem_text(p) if is_socks_proxy(p) else ""
        if why is not None:
            what = f"cannot be used (refused, no downgrade). {why}" if why else "is not a SOCKS proxy (refused, no downgrade)"
            raise ValueError(f"proxy pool entry {n} {what}")


def shard_host_to_proxy(host: str, proxies: list[str]) -> str:
    """Stable mapping of ``host`` to ONE pool member -- a host maps to the SAME
    endpoint for the LIFETIME of the app's configuration, not just one process.
    The circuit on that endpoint is named by ``_with_stream_isolation``, layered
    on top by the caller: by the host key itself when it is a short plain name,
    and otherwise by a digest under a key made per process (queue item 50(a)),
    so such a host asks for another circuit after a restart. Uses a cryptographic hash, never Python's built-in
    ``hash()`` -- CPython randomises string hashing per process
    (``PYTHONHASHSEED``) by default, which would reshuffle every host's
    endpoint on every restart, defeating the whole point of a stable mapping.
    """
    if not proxies:
        raise ValueError("shard_host_to_proxy requires a non-empty proxy list")
    digest = hashlib.sha256(host.encode("utf-8", errors="replace")).digest()
    idx = int.from_bytes(digest[:8], "big") % len(proxies)
    return proxies[idx]


def _pool_proxies(url: str, pool: tuple[str, ...], token: str | None) -> dict[str, str]:
    """The proxies one request to ``url`` uses under a pool: its host's sharded member,
    with the caller's stream-isolation token layered on (``_with_stream_isolation``)."""
    host = urlparse(url).hostname or ""
    member = _with_stream_isolation(shard_host_to_proxy(host, list(pool)), token)
    return {"http": member, "https": member}


def _protected_transport(settings: SafetySettings) -> tuple[str | None, tuple[str, ...], str | None]:
    """``(proxy, pool, refusal)`` for protected mode, the ONE reading both factories use.

    The pool when one is set (it takes precedence, as C10 ruled), else the single proxy,
    else a refusal. A pool with a non-SOCKS member is refused WHOLE, as ``save_settings``
    refuses to store one: "all-Tor or refused", never a per-host downgrade.

    Every address comes back spelled so that the PROXY looks site names up
    (``names_at_proxy``, row 1327): protected mode never does it on this computer.

    Before 2026-09-25 ``guarded_session`` read ``http_proxy`` alone, so protected mode with
    only a pool -- a configuration ``save_settings`` accepts -- sent every session this
    module builds (the MediaWiki API and its stream, dumps, ORES, OSM downloads, official
    statistics, DuckDuckGo discovery, the AI installer) out directly while articles went
    through the pool.
    """
    if getattr(settings, "read_failed", False):
        return None, (), READ_FAILED_REFUSAL
    # ``getattr``: a stand-in settings object without the field has no pool, which is
    # the reading that cannot widen what a session reaches.
    pool = tuple(getattr(settings, "http_proxies", None) or ())
    if pool:
        try:
            validate_socks_pool(list(pool))
        except ValueError as exc:
            return None, (), record_text(exc)
        return None, tuple(names_at_proxy(p) for p in pool), None
    if settings.http_proxy:
        why = proxy_address.problem_text(settings.http_proxy)
        if why:
            return None, (), f"{BAD_PROXY_REFUSAL} {why}"
        return names_at_proxy(settings.http_proxy), (), None
    return None, (), NO_PROXY_REFUSAL


def proxies_in_use(settings: SafetySettings) -> list[str]:
    """The proxy addresses protected mode sends through, spelled as they are used and without any user name or password: what the
    Settings page shows beside the address the user typed. Empty when no proxy is used (transparent mode, or a refusal)."""
    if not settings.is_protected:
        return []
    single, pool, _refusal = _protected_transport(settings)
    out = []
    for address in pool or ((single,) if single else ()):
        scheme, sep, rest = address.partition("://")
        out.append(f"{scheme}{sep}{rest.rpartition('@')[2]}" if sep else address.rpartition("@")[2])
    return out


def transport_summary(settings: SafetySettings) -> dict[str, Any]:
    """How a fetch through this module leaves the machine, as one token for the UI.

    ``kind`` is ``direct`` (protected mode off: any stored proxy is NOT used),
    ``proxy`` (one proxy), ``pool`` (a SOCKS pool, one member per host) or ``refused``
    (protected mode with no usable proxy: nothing is sent). S04-08's S5 (Q1014) puts
    this on every lane of the consent popup, and it is read through
    :func:`_protected_transport` -- the same reading both factories make -- so the
    popup cannot describe a transport the fetch path would not use. The popup used to
    derive it from ``http_proxy`` alone and said "fetches ride the proxy you
    configured" in transparent mode, where that proxy is ignored.

    The token carries no address of its own. A refusal's ``reason`` is a CODE
    (``no-proxy``, ``bad-address`` for one that cannot be used, or ``pool-not-socks`` for a pool
    refused whole), never the refusal's text: the popup draws its own translated sentence for each kind.
    """
    if getattr(settings, "read_failed", False):
        return {"kind": "unknown", "reason": "unreadable"}  # the UI's own "settings could not be read" line
    if not settings.is_protected:
        return {"kind": "direct"}
    _single, pool, refusal = _protected_transport(settings)
    if refusal is not None:
        reason = "no-proxy" if refusal == NO_PROXY_REFUSAL else "bad-address" if refusal.startswith(BAD_PROXY_REFUSAL) else "pool-not-socks"
        out: dict[str, Any] = {"kind": "refused", "reason": reason}
    elif pool:
        out = {"kind": "pool", "members": len(pool)}
    else:
        out = {"kind": "proxy"}
    if getattr(settings, "mode_unknown", False):
        # Row 250 (R766): the stored choice could not be read and the environment names a proxy, so ``read_failed`` is False and the
        # transport is real -- but nobody chose protected mode. The popup says so instead of "protected mode is on".
        out["stored"] = "unreadable"
    return out


def guarded_session(
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    isolation_token: str | None = None,
    egress_purpose: str | None = None,
    allowed_hosts: Iterable[str] | None = None,
    allowed_path_prefixes: Iterable[str] | None = None,
) -> GuardedSession:
    """Build a kill-switch-aware session that honours the protected-mode proxy.

    Three guarantees, the same the EthicalFetcher gives article fetches:
      * the global kill switch refuses new requests (airplane mode is real);
      * protected mode routes through the user's proxy (e.g. Tor) -- transport
        is NEVER silently downgraded to clearnet (a §0.5 non-negotiable);
      * an explicit User-Agent: callers pass the one their endpoint's policy
        requires (Wikimedia's API mandates a descriptive bot UA, even over Tor;
        the DuckDuckGo HTML endpoint wants a browser UA). In protected mode the
        session sends it only to :data:`DESCRIPTIVE_AGENT_HOSTS` and
        :data:`GENERIC_USER_AGENT` to every other host, so the app is not named
        where the operator asked not to be (R657, :meth:`GuardedSession.send`).

    ``isolation_token`` requests a dedicated Tor circuit for this session (see
    ``_with_stream_isolation``) so parallel downloads to one host don't share a
    single slow circuit. robots/politeness for these specific API/dump endpoints
    follows each service's own etiquette (handled at the call sites), not generic
    crawl robots -- blanket-applying it would wrongly block legitimate API use.

    ``egress_purpose`` opts THIS session into an operator-consented egress window
    (``src.ingest.egress_window``). Omitted -- the default, and every existing
    caller -- the session refuses under the kill switch exactly as before.

    ``allowed_hosts`` gives the session a list of the hosts it may talk to (hosts and
    leading-dot suffixes, :func:`_checked_hosts`): a request, or a redirect hop, to any
    other host is refused with :class:`RedirectRefused` before it is sent. Omitted -- the
    default, and every existing caller -- the session follows no list, as before.

    ``allowed_path_prefixes`` narrows that to directories (:func:`_checked_path_prefixes`, :func:`refuse_unlisted_path`) for a host that
    serves many tenants; give it together with ``allowed_hosts``. Omitted, the session follows no path list.
    """
    return _session_for(
        load_settings(),
        user_agent=user_agent,
        isolation_token=isolation_token,
        egress_purpose=egress_purpose,
        allowed_hosts=allowed_hosts,
        allowed_path_prefixes=allowed_path_prefixes,
    )


def _session_for(
    settings: SafetySettings,
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    isolation_token: str | None = None,
    egress_purpose: str | None = None,
    allowed_hosts: Iterable[str] | None = None,
    allowed_path_prefixes: Iterable[str] | None = None,
) -> GuardedSession:
    """``guarded_session`` built from the settings ``settings`` and no other read: a caller that keys a cache on a snapshot builds the
    session from that same snapshot, or a setting that flips between two reads caches a session of one transport under the key of
    the other."""
    s = GuardedSession()
    s.egress_purpose = egress_purpose
    s.allowed_hosts = _checked_hosts(allowed_hosts)  # before the early return below: the list holds in transparent mode too
    s.allowed_path_prefixes = _checked_path_prefixes(allowed_path_prefixes)  # likewise
    s.headers["User-Agent"] = user_agent
    # R768/R769: the transport it was built on, checked as it goes; inside a download run, the run's ONE watch
    run = current_run()
    if run is not None:
        run.bind(settings)  # a snapshot that already disagrees with the run stops it before this session sends anything
    s.transport_watch = run or TransportWatch.for_settings(settings)
    if not settings.is_protected:
        return s
    # R657: protected mode names the app to Wikimedia's hosts only; send() picks the agent per request and per redirect hop.
    s.protected_agent = user_agent
    s.headers["User-Agent"] = GENERIC_USER_AGENT
    proxy, pool, refusal = _protected_transport(settings)
    if refusal is not None:
        s.transport_refusal = refusal
    elif pool:
        # Each request shards its own host (``GuardedSession._send``). ``s.proxies`` is
        # set for anything that reads it; it is a pool member, never what decides.
        s.proxy_pool = pool
        s.isolation_token = isolation_token
        first = _with_stream_isolation(pool[0], isolation_token)
        s.proxies = {"http": first, "https": first}
    elif proxy:
        proxy = _with_stream_isolation(proxy, isolation_token)
        s.transport_proxy = proxy
        s.proxies = {"http": proxy, "https": proxy}
    return s


def make_fetcher(**overrides) -> EthicalFetcher:
    """Build an EthicalFetcher per the current safety settings.

    ``overrides`` (e.g. ``session=...`` for tests) pass straight through.

    C10: when the operator has configured a proxy POOL (``http_proxies``,
    protected mode only), it takes precedence over the single ``http_proxy`` --
    each host shards onto ONE pool member (``EthicalFetcher`` does the actual
    per-fetch sharding, since it needs the per-URL host). ``save_settings``
    already refuses a pool containing a non-SOCKS entry; ``_protected_transport``
    refuses one again here, by name, and ``EthicalFetcher`` re-validates at
    construction (the pool may be an older/hand-edited persisted file that
    predates that validation).

    Protected mode with no proxy at all raises :class:`TransportUnavailable`
    rather than returning a fetcher that would connect directly.
    """
    return _fetcher_for(load_settings(), **overrides)


def _fetcher_for(s: SafetySettings, **overrides) -> EthicalFetcher:
    """``make_fetcher`` for a settings object already read, so ``following_fetcher`` builds
    from the same reading it keys its cache on."""
    user_agent = GENERIC_USER_AGENT if s.is_protected else DEFAULT_USER_AGENT
    proxy: str | None = None
    proxy_pool: list[str] | None = None
    if s.is_protected:
        single, pool, refusal = _protected_transport(s)
        if refusal is not None:
            # Refused at construction, by name: an EthicalFetcher with no proxy would
            # fetch directly, and the caller (a pass, an endpoint) surfaces the message.
            raise TransportUnavailable(refusal)
        proxy_pool = list(pool) or None
        proxy = single
    params: dict[str, Any] = {
        "user_agent": user_agent,
        "min_interval_s": float(os.getenv("OO_FETCH_MIN_INTERVAL", "1.0")),
        "timeout": float(os.getenv("OO_FETCH_TIMEOUT", "30")),
        "proxy": proxy,
        "proxy_pool": proxy_pool,
        # Bounded retry/backoff for transient failures (finding BUG-02).
        "max_retries": int(os.getenv("OO_FETCH_MAX_RETRIES", "2")),
        "retry_backoff_s": float(os.getenv("OO_FETCH_RETRY_BACKOFF", "0.5")),
    }
    # The wall-clock bound on one body read (a tarpit refusal); the class default is ten
    # timeouts and never under two minutes, so only an operator who wants otherwise sets it.
    if os.getenv("OO_FETCH_BODY_DEADLINE"):
        params["body_deadline_s"] = float(os.environ["OO_FETCH_BODY_DEADLINE"])
    params.update(overrides)
    fetcher = EthicalFetcher(**params)
    # Row 1349: the fetch mode it was built under, checked as it goes; inside a download run, the run's ONE watch (as ``_session_for``)
    run = current_run()
    if run is not None:
        run.bind(s)
    fetcher.transport_watch = run or TransportWatch.for_settings(s)
    return fetcher


# --------------------------------------------------------------------------- #
# A long-lived fetcher that follows the transport setting
# --------------------------------------------------------------------------- #
_FOLLOWING_LOCK = threading.Lock()
_FOLLOWING: dict[str, tuple[tuple[Any, ...], Any]] = {}


def require_robots_allow(url: str, allowed_hosts: Iterable[str], *, user_agents: Iterable[str] = (), fetcher: Any = None) -> None:
    """Refuse unless ``url``'s robots.txt allows it, read through the ethical fetcher held to ``allowed_hosts``.

    For the guarded sessions that fetch a PAGE or a DOCUMENT rather than a published API or a data file (SECURITY.md,
    Transport): the session itself never reads robots.txt, so the caller asks here first. FAIL CLOSED: a robots.txt that
    cannot be read (refused, unreachable, a server error) raises :class:`~src.ingest.RobotsUnavailable`, and one that
    disallows the address raises :class:`~src.ingest.RobotsDisallowed`. A kill switch engaged before or during the read
    raises the fetcher's own named refusal (``FetchFailed`` with ``KILL_SWITCH_REFUSAL``), never a robots verdict.

    The read goes through :func:`make_fetcher` (its robots cache, transport, kill switch and connect-time SSRF guard), and
    every request it makes, each redirect hop included, must be https on a listed host (:func:`refuse_unlisted_host`), so a
    robots.txt that redirects elsewhere is a failure to read it, not a reason to follow. The address is checked against the
    fetcher's own User-Agent AND each of ``user_agents`` (the agent the caller's session actually sends): any one disallowed
    refuses."""
    from src.ingest import RobotsDisallowed, RobotsUnavailable

    hosts = _checked_hosts(allowed_hosts)
    if not hosts:
        raise ValueError("require_robots_allow needs at least one host")
    refuse_unlisted_host(url, hosts)
    f = fetcher if fetcher is not None else _host_held_fetcher(hosts)
    host_key, _target = f._robots_target(url)
    parsed = urlparse(url)
    f._enforce_robots(url, host_key, parsed)
    parser = f._get_robots(host_key, parsed) if user_agents else None
    if user_agents and parser is None:  # the decision just read expired in between: unread, so refuse as unavailable
        raise RobotsUnavailable(f"robots.txt for {_robots_shown(url)} could not be determined; refusing to fetch")
    for agent in user_agents:
        if parser is None or not parser.can_fetch(agent, url):
            raise RobotsDisallowed(f"robots.txt disallows {_robots_shown(url)} for the agent this request sends")


def _robots_shown(url: str) -> str:
    """Scheme, host and path of ``url``, never its query (a search query is the user's words)."""
    p = urlparse(url)
    return f"{p.scheme}://{p.hostname or ''}{p.path or '/'}"


def _host_held_fetcher(hosts: tuple[str, ...]) -> EthicalFetcher:
    """An :func:`make_fetcher` fetcher whose every request, redirect hop included, is held to ``hosts``."""
    fetcher = make_fetcher()
    real_get = fetcher.session.get

    def _get(u: str, *a: Any, **kw: Any) -> Any:
        try:
            refuse_unlisted_host(u, hosts)
        except RedirectRefused:
            raise BlockedTarget("refused: the address is not one this read may reach") from None
        kw["allow_redirects"] = False  # hops are walked one judged hop at a time by the fetcher, never by the library
        return real_get(u, *a, **kw)

    fetcher.session.get = _get  # type: ignore[method-assign, assignment]
    real_guard = fetcher._guard_target

    def _guard(host: str | None) -> None:
        if not host or not _host_listed(host.lower(), hosts):
            raise BlockedTarget("refused: the host is not one this read may reach")
        real_guard(host)

    fetcher._guard_target = _guard  # type: ignore[method-assign]

    # A robots.txt that leads off the list is refused as this caller's own limit, before the guard above, so it is not written to
    # the robots cache as the host's answer for every other caller (row 1522).
    def _listed(url: str) -> bool:
        refuse_unlisted_host(url, hosts)  # raises for one that is not, which refuses it
        return True

    fetcher._kept_to = _listed
    return fetcher


def _transport_key(s: SafetySettings) -> tuple[Any, ...]:
    """Everything ``_fetcher_for`` reads from the settings, and nothing else."""
    return (bool(s.is_protected), s.http_proxy, tuple(getattr(s, "http_proxies", None) or ()), bool(getattr(s, "read_failed", False)))


def following_fetcher(owner: str) -> EthicalFetcher:
    """The long-lived fetcher for one API module, rebuilt whenever the transport changes.

    ``src.api.markets``, ``src.api.hazards`` and ``src.api.ingestion`` each built one
    ``make_fetcher()`` at IMPORT time and kept it for the life of the process. Import
    happens before the operator unlocks an encrypted store, when the stored safety
    settings cannot be read and load from the pre-migration ``safety_settings.json``
    if one survives, or as their defaults. So on an encrypted install whose protected
    mode was saved in Settings, those three fetched directly, with the bot User-Agent,
    unless an older settings file happened to carry the same choice; and on any
    install, a switch to protected mode in Settings did not reach them before a
    restart. Found 2026-09-25.

    Kept long-lived rather than built per call so the in-memory politeness state (the
    per-host last-request stamps) survives between requests. A changed transport starts
    a fresh fetcher; the robots verdicts and the Crawl-delay schedule are persisted, so
    only the in-memory stamps are lost at that moment.
    """
    s = load_settings()
    key = _transport_key(s)
    with _FOLLOWING_LOCK:
        held = _FOLLOWING.get(owner)
        if getattr(s, "read_failed", False) and held is not None:
            held[1].transport_watch.bind(s)  # the setting could not be read: this fetcher refuses from now on, whatever it was built with (row 1349)
            return held[1]
        if held is None or held[0] != key or (held[1].transport_watch.latched and not getattr(s, "store_unreadable", False)):
            # Once stopped it never goes on; when the settings read again, a fresh one is built under them (as ``following_session``).
            held = (key, _fetcher_for(s))
            _FOLLOWING[owner] = held
        return held[1]


def following_session(owner: str, user_agent: str, *, allowed_hosts: Iterable[str] | None = None) -> GuardedSession:
    """The long-lived guarded session of one API client, rebuilt whenever the transport changes (``following_fetcher``'s twin for the
    clients that talk to a service's API and follow its own etiquette instead of ``robots.txt``: the MediaWiki and ORES clients).

    ``guarded_session`` decides the transport once, when it is built, so a client that keeps its session keeps the transport it was
    built with: a switch to protected mode in Settings would reach it only after a restart. Build it on first use (never at import:
    it reads the settings store) and ask here for it on every request.

    ``allowed_hosts`` is the client's host list (``guarded_session``); it is part of the key, so a session built with another list is
    another session."""
    s = load_settings()
    hosts = _checked_hosts(allowed_hosts)
    key = (*_transport_key(s), hosts, user_agent)
    name = f"session/{owner}"
    with _FOLLOWING_LOCK:
        held = _FOLLOWING.get(name)
        if getattr(s, "read_failed", False) and held is not None and held[0][-1] == user_agent and held[0][-2] == hosts:
            return held[1]  # the setting could not be read: keep the transport this was built with, never a direct one
        watch = getattr(held[1], "transport_watch", None) if held is not None else None
        if held is None or held[0] != key or (watch is not None and watch.latched and not getattr(s, "store_unreadable", False)):
            # R768/R769: a stopped session is never re-opened; once the settings read again, the next request gets a fresh one built
            # under the rules then in force (a short protected window or a passing unreadable store must not stop it for good).
            held = (key, _session_for(s, user_agent=user_agent, allowed_hosts=hosts))
            _FOLLOWING[name] = held
        return held[1]
