"""
Automatic retry of a bulk download that failed for a TRANSIENT reason (docket row 821).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Shared by the Wikipedia dump manager (``src/wiki/dumps.py``) and the map-region manager (``src/geo/osm_downloads.py``): which
failures are worth trying again, and how long to wait before the next attempt. Nothing here opens a socket, reads a setting or
starts a thread; the managers own the timer, the queue and the transport checks.

What retries by itself, and what does not:

* TRANSIENT -- a dropped or reset connection, a timeout, a body cut short, an HTTP 408/425/429 or a 5xx other than 501/505. The
  next attempt continues the partial file by Range, after ``backoff_delay`` (60 s doubling to an hour; a ``Retry-After`` header
  is honoured up to six hours), at most ``MAX_ATTEMPTS`` times in a row without a byte of progress (about a day in all).
* PERMANENT -- everything else: a 404/410 or any other 4xx, a full or read-only disk, a refused redirect or address, protected
  mode with no proxy, a checksum that did not match. These stay failed with their reason until the user resumes them.

A stop by airplane mode, by the operator or by a transport change never reaches this module: the managers handle those first,
and they never retry by themselves (R617, R768, R772).

Read by SHAPE (class names, ``exc.response.status_code``, ``errno``), so this module imports no HTTP library and stays off the
socket-importer allowlist (``tests/test_network_consent.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime

#: The first wait, in seconds; each further attempt doubles it, up to ``RETRY_CAP_S``.
RETRY_BASE_S = 60.0
#: The longest wait the backoff itself chooses.
RETRY_CAP_S = 3600.0
#: The longest wait a server's ``Retry-After`` may ask for; a longer one is capped here, not refused.
RETRY_AFTER_CAP_S = 6 * 3600.0
#: Attempts in a row without progress before the download stays failed: 60+120+...+3600 then hourly, about 25 hours in all.
MAX_ATTEMPTS = 30
#: A proxy that refuses or fails is retried too (Tor circuits come and go), but fewer times: it is more often a setting than a moment.
PROXY_MAX_ATTEMPTS = 6

# HTTP answers that say "try again later". 501 (not implemented) and 505 (version) are answers about the request, not the moment.
_TRANSIENT_HTTP = frozenset({408, 425, 429, 500, 502, 503, 504, 507, 508, 509, 520, 521, 522, 523, 524})
# Class names, anywhere in the exception's MRO, of a connection that dropped, timed out or ended early (requests, urllib3,
# http.client and the builtins). ``TransportUnavailable`` is a ConnectionError by design but means "protected mode has no proxy":
# a setting to fix, never a moment to wait out, so it is excluded by name before this set is read.
_TRANSIENT_NAMES = frozenset(
    {
        "ConnectionError",
        "Timeout",
        "TimeoutError",
        "ChunkedEncodingError",
        "ProtocolError",
        "IncompleteRead",
        "RemoteDisconnected",
        "IncompleteDownload",
    }
)
# A TLS failure is read as a certificate problem (an intercepting box, a wrong host, a clock far off): retrying sends the same
# handshake to the same answer. ``SSLError`` is a ConnectionError in requests, so it is excluded by name first.
_PERMANENT_NAMES = frozenset(
    {"TransportUnavailable", "ConnectTargetRefused", "RedirectRefused", "SSLError", "SSLCertVerificationError", "CertificateError"}
)


class IncompleteDownload(Exception):  # noqa: N818 - the name says what happened, as the HTTP libraries name theirs
    """The body ended before the length the server announced: transient, continued by Range on the next attempt."""


def http_status_of(exc: BaseException) -> int | None:
    """The HTTP status an ``HTTPError``-shaped exception carries, or ``None``."""
    code = getattr(getattr(exc, "response", None), "status_code", None)
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def retry_after_s(exc: BaseException, *, now: datetime | None = None) -> float | None:
    """The ``Retry-After`` the failed answer carried, in seconds (both header forms), capped at ``RETRY_AFTER_CAP_S``."""
    headers = getattr(getattr(exc, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:  # noqa: BLE001 - an odd headers object is an absent header
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    if text.isascii() and text.isdigit():
        if len(text) > 12:
            return RETRY_AFTER_CAP_S
        return min(float(text), RETRY_AFTER_CAP_S)
    from email.utils import parsedate_to_datetime

    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    secs = (when - (now or datetime.now(UTC))).total_seconds()
    return min(max(0.0, secs), RETRY_AFTER_CAP_S)


def is_transient(exc: BaseException) -> bool:
    """True when the failure is worth an automatic retry (see the module docstring); False keeps it failed for the user."""
    names = {c.__name__ for c in type(exc).__mro__}
    if names & _PERMANENT_NAMES:
        return False
    code = http_status_of(exc)
    if code is not None and "HTTPError" in names:
        return code in _TRANSIENT_HTTP
    # Anything else stays failed: a full or read-only disk (waiting does not free it; the user resumes once there is room), a
    # local file error, a checksum that did not match, an error this module does not know.
    return bool(names & _TRANSIENT_NAMES)


def backoff_delay(attempt: int, retry_after: float | None = None) -> float:
    """Seconds to wait before attempt ``attempt`` + 1 (``attempt`` counts from 1): doubling from ``RETRY_BASE_S`` up to
    ``RETRY_CAP_S``, or the server's ``Retry-After`` when it asks for longer (capped at ``RETRY_AFTER_CAP_S``)."""
    n = max(1, int(attempt))
    own = min(RETRY_CAP_S, RETRY_BASE_S * (2 ** min(n - 1, 20)))
    if retry_after is not None and retry_after > own:
        return min(float(retry_after), RETRY_AFTER_CAP_S)
    return own


def attempt_limit(label: str | None) -> int:
    """How many attempts in a row a failure with this label (``download_failure_label``) gets: fewer for a proxy failure."""
    return PROXY_MAX_ATTEMPTS if (label or "").startswith("ProxyError") else MAX_ATTEMPTS


def range_already_complete(status_code: int, headers, have: int) -> bool:
    """A 416 answer to ``Range: bytes=<have>-`` whose ``Content-Range: bytes */N`` says the file is exactly ``have`` bytes: the
    partial file is the whole file (the process stopped after the last chunk, before it said "done")."""
    if status_code != 416 or have <= 0:
        return False
    try:
        raw = str(headers.get("Content-Range") or "").strip()
    except Exception:  # noqa: BLE001 - an odd headers object is an absent header
        return False
    if not raw.startswith("bytes */"):
        return False
    tail = raw[len("bytes */"):]
    return tail.isascii() and tail.isdigit() and len(tail) < 20 and int(tail) == have


# --------------------------------------------------------------------------- a retry due after the shutdown began (row 840)

#: How many shutdowns have begun in this process (``note_shutdown``). A count, not a flag, so an app started again in the same
#: process (the tests' lifespans) needs no reset: a retry planned before a shutdown stays dead, one planned after it runs.
_SHUTDOWNS = 0
#: True while this process is on its way out (a stop was requested, signalled or reached the lifespan's shutdown): a retry
#: planned from then on gets no timer (``exiting``). NOT set by the panic wipe's own stop, after which the process can
#: legitimately live on and retry. Cleared when an app starts (``allow_retry_timers``).
_EXITING = False


def note_shutdown(*, exiting: bool = True) -> None:
    """A shutdown has begun: every retry planned so far does nothing when its timer fires (the timers are daemon threads no stop
    joins; they end with the process). Called where a stop is requested (the power button and the stops that reuse it), where
    the process signals itself, at the lifespan shutdown's first step, and by the job stop of the panic wipe and the data-drive
    restart. ``exiting=False`` is for a stop after which the process may go on living (the panic wipe): the retries planned
    before it are dead, later ones are planned as usual. Two plain assignments: safe from a signal handler."""
    global _SHUTDOWNS, _EXITING
    _SHUTDOWNS += 1
    if exiting:
        _EXITING = True


def exiting() -> bool:
    """True while the process is on its way out: a retry planned now gets no timer (it could only fire into a process that is
    closing its database). The entry keeps its planned time, so the next start shows it stopped by the restart."""
    return _EXITING


def allow_retry_timers() -> None:
    """An app is starting: retries get their timers again (an earlier app in this process, the tests' lifespans, ended)."""
    global _EXITING
    _EXITING = False


def unless_shutdown(fn):
    """Wrap a retry timer's callback so it runs only while no shutdown has begun since this call (the moment the retry is
    planned). Fired later, it returns False without calling ``fn``: nothing is queued and no fetch starts on a process that is
    going down. The entry keeps its failed state in memory; the next start shows it stopped by the restart, as for any retry the
    exit cut short."""
    seen = _SHUTDOWNS

    def _run(*args):
        if seen != _SHUTDOWNS:
            return False
        return fn(*args)

    return _run


def download_failure_label(exc: BaseException) -> str:
    """The reason kept on a failed entry: the class name, and the HTTP status when there is one (never a URL or a body)."""
    code = http_status_of(exc)
    return f"{type(exc).__name__} {code}" if code is not None else type(exc).__name__
