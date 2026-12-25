"""The one networked step of the conflict lane: one UCDP release file from ucdp.uu.se, on a consented click (row 1149).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT IS ASKED FOR, AND NOTHING ELSE (the coordinator's 2026-12-18 ruling on row 1149). Exactly the URLs written in
:data:`RELEASES` for this version of the app: no directory listing is read and no file name is guessed, so a release UCDP
publishes later comes either with a later version of the app or as a file the person downloads and imports themselves
(``POST /api/conflict/import``, which works in airplane mode). A missing file, a wrong content type, a file of another version
or an unexpected header is refused with a plain message naming what was found, and NOTHING falls back to another URL.

THE HOST. ``ucdp.uu.se`` alone, ``https`` only, held to ``/downloads/ged/`` and ``/downloads/candidateged/``; robots.txt is
read first and fails closed (:func:`src.safety.fetcher.require_robots_allow`). A redirect to any other host is refused before
it is sent, and so is a redirect to any other address on the same host (the session follows no redirect at all): the file
read is the one at the fixed URL or nothing, since its robots verdict and the version its name carries are both about that URL. UCDP's API host (``ucdpapi.pcr.uu.se``) now asks for an access token, so under V1-2 it is never contacted.

WHAT LEAVES THE COMPUTER. One robots.txt read and one GET of a fixed public file. Nothing from the library, no key, no name and
no contact detail; the User-Agent is the app's descriptive bot agent (``OpenOmniscienceBot/<version>``) and, in protected
mode, the generic browser agent (R657). UCDP sees
this computer's address and the time, as any server does; the consent text says so.

THE URLS ARE NOT VERIFIED FROM THE BUILD SANDBOX, which cannot reach the host: they come from UCDP's download center as
recorded on :data:`UCDP_FILES_AS_OF`. A wrong one fails safely and visibly (the operator's networked check, Plan's list).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from src.ingest import kill_switch_active
from src.ingest.fetch_verdict import NETWORK_REFUSED

#: When the release URLs below were taken from UCDP's download center (NOT a live verification from this sandbox).
UCDP_FILES_AS_OF = "2026-12"

UCDP_HOST = "ucdp.uu.se"
UCDP_HOSTS = (UCDP_HOST,)
UCDP_PATHS = ("/downloads/ged/", "/downloads/candidateged/")

#: The releases this version of the app fetches: one per dataset, each a fixed URL. ``approx_bytes`` is what UCDP lists, for
#: the consent text; the download is bounded by ``files.MAX_FILE_BYTES`` whatever it says.
RELEASES: dict[str, dict[str, Any]] = {
    "ged": {"version": "26.1", "url": "https://ucdp.uu.se/downloads/ged/ged261-csv.zip", "approx_bytes": 39_122_522},
    "candidate": {
        "version": "26.0.10", "url": "https://ucdp.uu.se/downloads/candidateged/GEDEvent_v26_0_10.csv",
        "approx_bytes": 1_960_000,
    },
}

#: Content types a release may come with. A missing header is left to the bytes' own checks; ``text/html`` never passes.
_ZIP_TYPES = ("application/zip", "application/x-zip-compressed", "application/octet-stream", "application/x-zip")
_CSV_TYPES = ("text/csv", "text/plain", "application/csv", "application/octet-stream", "application/vnd.ms-excel")

#: Why a load stored nothing: one fixed token each, for the status line and the diagnostics (never an exception's text).
FAILURE_REASONS = (
    "kill_switch", "robots_disallowed", "robots_unreadable", "not_found", "http_error", "wrong_content_type", "wrong_version", "redirected",
    "not_a_release", "too_large", "empty_release", "protected_mode", "network", "stopped", "other",
)


class FetchRefused(ValueError):
    """A fetched answer this lane will not read; ``reason`` is one of :data:`FAILURE_REASONS`."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _session() -> Any:
    from src.safety.fetcher import guarded_session

    session = guarded_session(allowed_hosts=UCDP_HOSTS, allowed_path_prefixes=UCDP_PATHS)
    # No redirect is followed, not even on this host: the first 3xx is refused before a second request is sent.
    session.max_redirects = 0
    return session


def _content_type(resp: Any) -> str:
    raw = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    return raw


def download(dataset: str, *, session: Any = None, robots: Callable[[str], None] | None = None) -> tuple[bytes, str]:
    """The bytes of this app's release for ``dataset``, and the file name its URL ends in. Refused, named, otherwise."""
    from src.conflict.files import MAX_FILE_BYTES
    from src.ingest import RobotsDisallowed, RobotsUnavailable
    from src.safety.fetcher import require_robots_allow
    from src.safety.settings import GENERIC_USER_AGENT
    from src.stats.fetch import BodyTooLarge, _bounded_get

    rel = RELEASES[dataset]
    url = rel["url"]
    if kill_switch_active():
        raise RuntimeError(NETWORK_REFUSED)
    try:
        (robots or (lambda u: require_robots_allow(u, UCDP_HOSTS, user_agents=(GENERIC_USER_AGENT,))))(url)
    except RobotsDisallowed:
        raise FetchRefused("robots_disallowed", "ucdp.uu.se's robots.txt does not allow this file; nothing was downloaded") from None
    except RobotsUnavailable:
        raise FetchRefused("robots_unreadable", "ucdp.uu.se's robots.txt could not be read, so nothing was downloaded") from None
    if kill_switch_active():
        raise RuntimeError(NETWORK_REFUSED)
    http = session if session is not None else _session()
    try:
        resp = _bounded_get(http, url, max_chars=MAX_FILE_BYTES // 4)
    except BodyTooLarge:
        raise FetchRefused("too_large", f"the file went past {MAX_FILE_BYTES} bytes; reading stopped") from None
    final = getattr(resp, "url", None)
    if isinstance(final, str) and final and final != url:
        raise FetchRefused("redirected", "ucdp.uu.se sent this release's address to another one; nothing was read or stored")
    status = int(resp.status_code)
    if status == 404:
        raise FetchRefused("not_found", "ucdp.uu.se has no file at this release's address (404); nothing else was tried")
    if status != 200:
        raise FetchRefused("http_error", f"ucdp.uu.se answered HTTP {status}; nothing was stored")
    kind = _content_type(resp)
    allowed = _ZIP_TYPES if url.endswith(".zip") else _CSV_TYPES
    if kind and kind not in allowed:
        raise FetchRefused("wrong_content_type", "ucdp.uu.se sent a file of a type a release never has; nothing was stored")
    return bytes(resp.content), url.rsplit("/", 1)[-1]


def _chain(exc: BaseException):
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def failure_reason(exc: BaseException, origin: str = "fetch") -> str:
    """The fixed token for why a load stored nothing (never the exception's own words).

    Only a refusal BY the kill switch is named as one (invariant #14e's corollary, both ways): our own refusal sentences are
    recognised at the START of an exception's text (R298), anywhere in its chain, and a transport error counts as the switch's
    only while the switch is on. An import, or a file that fails its checks, is never blamed on the setting."""
    from src.conflict.files import ReleaseRefused
    from src.conflict.store import EmptyRelease
    from src.ingest.fetch_verdict import is_kill_switch_refusal
    from src.safety.fetcher import RedirectRefused

    if isinstance(exc, FetchRefused):
        return exc.reason
    if isinstance(exc, EmptyRelease):
        return "empty_release"
    if isinstance(exc, ReleaseRefused):
        return exc.reason
    if isinstance(exc, InterruptedError):
        return "stopped"
    chain = list(_chain(exc))
    for e in chain:
        text = str(e)
        names = {c.__name__ for c in type(e).__mro__}
        if "AirplaneModeError" in names or text.startswith(NETWORK_REFUSED) or is_kill_switch_refusal(text):
            return "kill_switch"
    for e in chain:
        if isinstance(e, RedirectRefused):
            return "redirected"
    names = set().union(*({c.__name__ for c in type(e).__mro__} for e in chain))
    if names & {"TransportStopped", "TransportChanged", "TransportUnavailable"}:
        return "protected_mode"
    if names & {"ConnectionError", "Timeout", "RequestException", "OSError"}:
        # The SSRF guard's refusals (a name answering with a private address) land here too: a network problem, never a
        # redirect UCDP sent. An import makes no request, so its own errors are never the switch's.
        return "kill_switch" if origin == "fetch" and kill_switch_active() else ("network" if origin == "fetch" else "other")
    return "other"
