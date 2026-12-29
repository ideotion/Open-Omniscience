"""
Email / newsletter ingestion into the unified corpus.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Newsletters and mailing-list traffic are first-class sources for investigative
work. Rather than a parallel store, parsed emails become Article rows (with
``author`` = sender, ``published_at`` = Date header), so they are searched,
deduplicated, exported and correlated by exactly the same machinery as web
articles -- the "one unified corpus" principle.

The IMAP connection is injectable so the parse + store path (the deterministic,
valuable part) is fully testable without a live mail server. Privacy: this only
touches mailboxes the operator explicitly configures; nothing leaves the machine.
"""

from __future__ import annotations

import contextlib
import email
import errno
import imaplib
import ipaddress
import logging
import os
import poplib
import re
import selectors
import socket
import ssl
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.header import decode_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Any, cast

from sqlalchemy import ColumnElement, Table, and_
from sqlalchemy.orm import Session

from src.database.models import Article, Source
from src.database.stand_in import is_a_stand_in_source
from src.database.write import is_locked_error, run_write_with_retry
from src.ingest.newsletter_source import parse_list_id
from src.monitoring.secret_scrub import log_failure, record_text
from src.privacy.link_sanitizer import SanitizedLink, SanitizeStats, sanitize_text_links
from src.utils.markup_blocks import strip_html_comments, strip_html_tags, strip_style_script
from src.utils.url_utils import generate_content_hash

_LOG = logging.getLogger(__name__)

# The ingest channel stamped on a source this module CREATES for a resolved publisher.
# It mirrors src/api/ingestion.py's _IMPORT_SOURCE_TYPE deliberately rather than
# importing it: ingest must not depend on the API layer, and a newsletter is a CHANNEL
# (never the Source.source_type default "news", which mislabels every import).
_NEWSLETTER_SOURCE_TYPE = "newsletter"

# Order matters in _strip_html: <style>/<script> BLOCKS (content + tags) and HTML
# COMMENTS must go BEFORE the generic tag strip — otherwise the CSS/JS text survives
# as body content and Outlook/MSO conditional comments (which contain '>') defeat a
# naive <[^>]+> regex, leaking '-->' fragments. (Field test 2026-06-20.)
# The three strips are the LINEAR forms in src.utils.markup_blocks, byte-identical to the
# regexes they replace (``<(style|script)\b[^>]*>.*?</\1\s*>``, ``<!--.*?-->``, ``<[^>]+>``),
# which were K*N on an unclosed opener: MEASURED 42.7 s for 280 KB of ``<style>`` and 30.7 s
# for 160 KB of ``<!--`` (4x per doubling) under a 36 MiB per-message cap, so one newsletter
# the person did not write could hold the import for hours (audit recheck P1, 2026-11-13).


@dataclass
class ParsedEmail:
    message_id: str
    subject: str
    from_addr: str
    date: datetime | None
    body_text: str
    # Anonymisation outcome. The recipient is NEVER stored; these are only the
    # counts of what anonymisation did, surfaced to the user as honest feedback.
    sanitize: SanitizeStats = field(default_factory=SanitizeStats)
    redactions: int = 0
    # The SENDING mail-server IP read from the Received chain (recipient-safe: it is
    # the sender's infrastructure, not the recipient). None when the chain carries no
    # public IP; ``sender_ip_reason`` states why. Deduced/approximate — a relay or
    # forwarder may sit between it and the true origin (stated in the reason).
    sender_ip: str | None = None
    sender_ip_reason: str | None = None
    # RFC 2919 List-Id -- the ruled KEEP metadata field (2026-06-15 clause (a)) and
    # the stable newsletter key. Recipient-SAFE by construction: it names the LIST,
    # never a subscriber, which is exactly why the same ruling keeps it and drops
    # List-Unsubscribe (that one carries a per-recipient token). ``None`` when the
    # message carries no such header -- absent, never an invented identifier.
    list_id: str | None = None
    # Per-URL sanitiser outcomes for every link found in the body (SOURCE-MANAGEMENT
    # ASKS ruling #1: cleaned newsletter links must be able to become sources). A
    # tracker-wrapped entry's ``url`` is the bare wrapper ``scheme://host`` -- the
    # caller (``_email_link_rows``) MUST filter those out before seeding ArticleLink.
    links: list[SanitizedLink] = field(default_factory=list)


def _decode_part(part: Message) -> str:
    """Decode a message part's bytes using its declared charset (not just UTF-8).

    Ignoring the charset corrupts every non-UTF-8 newsletter (iso-8859-1,
    windows-1252, ...) into mojibake, poisoning the stored content, its hash, the
    search index and word count.
    """
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    # get_payload(decode=True) returns bytes (or None, handled above); typeshed's
    # overloads cannot express that, so the union it infers includes Message.
    raw = cast(bytes, payload)
    try:
        return raw.decode(charset, errors="replace")
    except (LookupError, ValueError):
        return raw.decode("utf-8", errors="replace")


def _strip_html(html_text: str) -> str:
    """Reduce an HTML email part to clean, readable plain text.

    Drops <style>/<script> blocks ENTIRELY (their CSS/JS must never survive as body
    text), then HTML comments (incl. MSO conditional comments containing '>'), then
    every remaining tag, then DECODES HTML entities (&nbsp;, &#8202;, &copy;,
    &rsquo; …) and collapses whitespace — including non-breaking / hair / zero-width
    spaces — so the stored copy carries no markup noise (field test 2026-06-20).
    """
    text = strip_style_script(html_text)
    text = strip_html_comments(text)
    text = strip_html_tags(text)
    text = unescape(text)
    text = text.replace("\u200b", "").replace("\ufeff", "")  # strip zero-width chars
    return re.sub(r"\s+", " ", text).strip()


def _extract_body(msg: Message) -> str:
    """Prefer text/plain; fall back to stripped text/html."""
    if msg.is_multipart():
        plain, html = None, None
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain" and plain is None:
                plain = part
            elif ctype == "text/html" and html is None:
                html = part
        if plain is not None:
            txt = _decode_part(plain).strip()
            if txt:  # fall through to HTML when the text/plain part is empty
                return txt
        if html is not None:
            return _strip_html(_decode_part(html))
        return ""
    if msg.get_content_type() == "text/html":
        return _strip_html(_decode_part(msg))
    return _decode_part(msg).strip()


def _header(msg: Message, name: str, default: str = "") -> str:
    """Return a header decoded to a clean str (RFC2047-aware, never a Header object)."""
    raw = msg.get(name)
    if raw is None:
        return default
    try:
        parts = decode_header(str(raw))
        return "".join(
            (b.decode(enc or "utf-8", errors="replace") if isinstance(b, bytes) else b)
            for b, enc in parts
        ).strip()
    except Exception:
        return str(raw).strip()


# Headers that carry the recipient (or a per-recipient token). They are read
# transiently -- ONLY to redact any echo of the recipient address from the stored
# text -- and then discarded. This is the "anonymise at ingest" rule: the corpus
# keeps the sender side, never the subscriber.
_RECIPIENT_HEADERS = ("To", "Cc", "Bcc", "Delivered-To", "X-Original-To")


def _recipient_addresses(msg: Message) -> set[str]:
    """Collect recipient addresses from the message, for redaction only (never stored)."""
    addrs: set[str] = set()
    for name in _RECIPIENT_HEADERS:
        for raw in msg.get_all(name, []):
            for _disp, addr in getaddresses([str(raw)]):
                addr = addr.strip().lower()
                if "@" in addr:
                    addrs.add(addr)
    return addrs


def _redact(text: str, addrs: set[str]) -> tuple[str, int]:
    """Replace any literal recipient address in ``text`` with a marker.

    Conservative on purpose: only the full address is redacted (redacting a bare
    local-part would risk nuking common words). Returns ``(text, count)``.
    """
    if not text or not addrs:
        return text, 0
    count = 0
    out = text
    for addr in addrs:
        out, n = re.subn(re.escape(addr), "[recipient]", out, flags=re.IGNORECASE)
        count += n
    return out, count


# Bracketed IP literals as they appear in Received headers:
#   from mail.example.com (mail.example.com [203.0.113.5]) by ...
#   from [203.0.113.5] by ...            /  from x (x [IPv6:2001:db8::1]) by ...
_RECEIVED_IP_RE = re.compile(r"\[(?:IPv6:)?([0-9A-Fa-f:.]+)\]")


def sender_origin_ip(msg: Message) -> tuple[str | None, str | None]:
    """Deduce the SENDING mail-server IP from the message's Received chain.

    Received headers are prepended at each hop, so ``get_all("Received")`` runs
    newest→oldest; the OLDEST (last) header is written by the first server that took
    the message from the sender, so we scan oldest→newest and return the first
    PUBLIC (globally-routable) IP we find — closest to the true origin. Private /
    loopback / link-local / reserved addresses (internal relays) are skipped, and a
    garbage token never becomes an IP (``ipaddress`` validates each).

    Returns ``(ip, None)`` on a hit, else ``(None, reason)``. This is recipient-safe
    (the sender's own infrastructure, like the ``server_ip`` we already capture for
    web articles) and DEDUCED — a relay/forwarder may sit between it and the real
    origin, and a stripped/rewritten chain yields no IP rather than a guess. No
    network: the IP is read from bytes already in the ``.eml``.
    """
    received = msg.get_all("Received")
    if not received:
        return None, "no Received headers in the message"
    saw_any_ip = False
    for hdr in reversed(received):  # oldest hop first
        for token in _RECEIVED_IP_RE.findall(hdr or ""):
            try:
                addr = ipaddress.ip_address(token)
            except ValueError:
                continue
            saw_any_ip = True
            if addr.is_global:
                return addr.compressed, None
    reason = (
        "Received chain has only private/reserved hops (internal relay)"
        if saw_any_ip
        else "no IP literal in the Received chain (stripped or rewritten)"
    )
    return None, reason


def parse_email(raw: bytes) -> ParsedEmail:
    """Parse an RFC822 message into the (anonymised) fields we store.

    The recipient is NEVER stored: To/Cc/... are read only to redact any echo of
    the recipient from the subject and body, then discarded. Links are de-tracked
    (recipient query-tokens stripped, server-side wrappers flagged) before storage
    so the corpus carries no per-subscriber identifiers. ``from_addr`` is the
    sender, which is recipient-safe and kept; so is ``list_id``, which identifies
    the LIST and not the subscriber.
    """
    msg = email.message_from_bytes(raw)
    date = None
    if msg.get("Date"):
        try:
            date = parsedate_to_datetime(msg["Date"])
        except (TypeError, ValueError):
            date = None
    message_id = _header(msg, "Message-ID")
    if not message_id:
        message_id = f"no-id-{generate_content_hash(raw.decode(errors='replace'))[:16]}"

    subject = _header(msg, "Subject", "(no subject)")
    body_text, stats, links = sanitize_text_links(_extract_body(msg))

    recipients = _recipient_addresses(msg)
    subject, r1 = _redact(subject, recipients)
    body_text, r2 = _redact(body_text, recipients)
    sender_ip, sender_ip_reason = sender_origin_ip(msg)

    return ParsedEmail(
        message_id=message_id,
        subject=subject,
        from_addr=_header(msg, "From"),
        date=date,
        body_text=body_text,
        sanitize=stats,
        redactions=r1 + r2,
        sender_ip=sender_ip,
        sender_ip_reason=sender_ip_reason,
        list_id=parse_list_id(_header(msg, "List-Id") or None),
        links=links,
    )


def _refuse_if_offline() -> None:
    """Airplane gate for live mailbox fetches (ruling #11): no socket while offline.

    Deferred import (``src.ingest`` is this module's own package) to avoid any
    import-order coupling, matching the pattern used elsewhere.
    """
    from src.ingest import kill_switch_active
    from src.ingest.fetch_verdict import NETWORK_REFUSED

    if kill_switch_active():
        raise RuntimeError(NETWORK_REFUSED)


class MailboxPull(list):  # type: ignore[type-arg]
    """The raw messages one live pull fetched, newest last, as a ``list[bytes]``.

    ``stopped`` is True when airplane mode was engaged DURING the pull (R640): the list then holds only the messages fetched before the
    Stop, which are kept, and the connection was closed without sending another command. A caller reports that as the operator's Stop,
    never as the size of the mailbox.
    """

    stopped: bool = False


def _stop_requested() -> bool:
    """The switch, read again before every mailbox command and every message (R640)."""
    from src.ingest import kill_switch_active

    return kill_switch_active()


class _MailboxStopped(Exception):
    """Raised from inside imaplib when it would send a command of its own after the Stop (R640): never leaves this module."""


#: Seconds a live mailbox pull waits on any one read or write before it gives up (R647). Bounded, so a stalled server cannot hold a pull
#: for ever; the Stop does not wait for it, because it shuts the socket down itself.
MAILBOX_TIMEOUT_S = 60.0


class MailboxTlsRefusal(OSError):
    """A mailbox pull refused before LOGIN/USER because the connection could not be made private and checked (R650, R651)."""


class MailboxCertificateError(MailboxTlsRefusal):
    """The mail server's TLS certificate failed verification (R650): the pull is refused before LOGIN, so no credential is sent."""


class MailboxStarttlsError(MailboxTlsRefusal):
    """A plain-port pull whose server does not offer, or would not start, STARTTLS (R651): a password is never sent in plaintext."""


#: imaplib's error class (``abort`` and ``readonly`` are its subclasses): the server's line is in its text (R653).
_IMAP_ERROR = imaplib.IMAP4.error


class MailboxServerError(Exception):
    """A mailbox pull ended by the mail server's own error reply (R653): named in fixed words, the reply never quoted. imaplib and
    poplib put the server's line in their exceptions, and a greeting or CAPABILITY reply on a plain port comes before STARTTLS, so
    anyone on the path can write it; a line can be up to a megabyte long."""


#: What the server's error ended, by the step the pull was at (R653). Each sentence says whether the password went out.
_SERVER_ERROR_WORDS = {
    "greeting": "sent a greeting or capability reply the pull could not use, or closed the connection, before logging in; no password "
    "was sent",
    "preauth": "greeted the pull as already logged in (PREAUTH), which a pull does not accept; no password was sent",
    "login": "refused the login, or closed the connection during it. Check the user name and password",
    "read": "answered a mailbox command with an error after logging in",
}


def _server_error(host: str, port: int, step: str) -> MailboxServerError:
    return MailboxServerError(f"the mail server {host} on port {port} {_SERVER_ERROR_WORDS[step]}; the server's own reply is not shown.")


def _starttls_refusal(host: str, port: int, why: str) -> MailboxStarttlsError:
    return MailboxStarttlsError(
        f"refused before logging in, no password sent: the mail server {host} on port {port} {why}, and a mailbox password is never sent "
        "unencrypted. Use the server's TLS port (993 for IMAP, 995 for POP3) or a server that offers STARTTLS."
    )


def _mailbox_tls_context() -> ssl.SSLContext:
    """The TLS context of every mailbox pull (R650): the platform's trust store, the certificate chain AND the host name checked
    (``ssl.create_default_context``). The stdlib's own default for imaplib/poplib verifies neither, which left LOGIN/PASS open to
    anyone able to answer for the server. There is deliberately no switch that turns the checks off. TLS 1.2 is the floor, set here
    and not only left to the default (CodeQL on #1898: the default's floor depends on the Python and OpenSSL build)."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


#: OpenSSL's wrapping of the reason: "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: <reason> (_ssl.c:NNNN)".
_OPENSSL_VERIFY_REASON = re.compile(r"certificate verify failed: (?P<reason>.+?)(?: \(_ssl\.c:\d+\))?$")


def _certificate_refusal(host: str, scrubbed: str, *, sent: str = "no command or password sent") -> MailboxCertificateError:
    """The honest refusal (R650). ``scrubbed`` is OpenSSL's text as ``record_text`` keeps it (the mailbox password and every held
    passphrase out of it); only its reason is quoted ("self-signed certificate", "Hostname mismatch, ..."), so the sentence fits
    the job status's 300 characters with what matters first: refused, what was not sent, why. ``sent`` says what was not sent: on a
    plain port the CAPABILITY/STARTTLS commands went out before the upgrade (R651), so only the password was not."""
    found = _OPENSSL_VERIFY_REASON.search(scrubbed)
    reason = found.group("reason") if found else scrubbed
    return MailboxCertificateError(
        f"refused before logging in, {sent}: the TLS certificate of the mail server {host} failed its check ({reason}). "
        "Check the server name and port."
    )


#: OpenSSL's wrapping of any other TLS failure: "[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:NNNN)".
_OPENSSL_REASON = re.compile(r"^(?:\[SSL: [A-Z0-9_]+\] )?(?P<reason>.+?)(?: \(_ssl\.c:\d+\))?$")


#: The advice after a TLS failure on a TLS port, and after one that followed an accepted STARTTLS (security reads on #1898: "143/110
#: upgrade with STARTTLS" misled a user of the app's form, which always speaks TLS at once).
_TLS_PORT_HINT = "Check the port: a mail server's TLS port is usually 993 for IMAP and 995 for POP3."
_STARTTLS_HINT = "The server accepted the upgrade to TLS, but no TLS connection followed."


def _tls_refusal(host: str, port: int, scrubbed: str, *, sent: str, hint: str = _TLS_PORT_HINT) -> MailboxTlsRefusal:
    """A TLS connection that failed for another reason than the certificate (a plain server on a TLS port, a server that only speaks
    TLS 1.0/1.1, a broken handshake): refused like the certificate, naming the host, the port and OpenSSL's reason (security read B
    on #1895: these used to surface as OpenSSL's raw text, with neither the server nor what was not sent)."""
    found = _OPENSSL_REASON.search(scrubbed)
    reason = found.group("reason") if found else scrubbed
    return MailboxTlsRefusal(
        f"refused before logging in, {sent}: no TLS connection could be made with the mail server {host} on port {port} ({reason}). {hint}"
    )


#: How often a TCP connect in progress reads the switch again (R652). The Stop also shuts the registered socket down, which ends a
#: connect at once where the platform aborts a connect on shutdown (Linux); this slice is the bound everywhere else.
_CONNECT_STOP_SLICE_S = 0.1

#: connect_ex's "in progress" answers: POSIX, and Windows' WSAEWOULDBLOCK.
_CONNECT_IN_PROGRESS = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EAGAIN, errno.EALREADY, 10035}


def _connect_watching_stop(sock: socket.socket, address: Any, timeout: float | None) -> None:
    """Connect ``sock`` (already registered for the Stop) to ``address``, reading the switch while the connect is in progress (R652).
    Bounded by ``timeout`` as ``socket.create_connection`` is; raises ``_MailboxStopped`` on a Stop, an ``OSError`` otherwise."""
    deadline = None if timeout is None else time.monotonic() + timeout
    sock.setblocking(False)
    if _stop_requested():
        raise _MailboxStopped
    rc = sock.connect_ex(address)
    if rc != 0 and rc not in _CONNECT_IN_PROGRESS:
        raise OSError(rc, os.strerror(rc))
    # A selector, not select.select: that refuses a descriptor numbered 1024 or more (security read A on #1899), which a process with
    # a raised open-file limit reaches; DefaultSelector is epoll/kqueue/poll where they exist, and on Windows watches failures too.
    waiter = selectors.DefaultSelector()
    waiter.register(sock, selectors.EVENT_WRITE)
    try:
        _wait_for_connect(sock, waiter, rc, deadline)
    finally:
        waiter.close()
    if _stop_requested():
        raise _MailboxStopped
    sock.settimeout(timeout)


def _wait_for_connect(sock: socket.socket, waiter: selectors.BaseSelector, rc: int, deadline: float | None) -> None:
    """The in-progress part of :func:`_connect_watching_stop`: wait in slices, reading the switch between them."""
    while rc != 0:
        if _stop_requested():
            raise _MailboxStopped
        wait = _CONNECT_STOP_SLICE_S
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out")
            wait = min(wait, remaining)
        if waiter.select(wait):
            rc = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if rc != 0:
                if _stop_requested():  # the Stop shut the socket down mid-connect
                    raise _MailboxStopped
                raise OSError(rc, os.strerror(rc))
            break


def _connect_registered(host: str, port: int, timeout: float | None) -> socket.socket:
    """``socket.create_connection`` with each candidate socket registered for the Stop BEFORE its connect (R652): a Stop cuts a stalled
    TCP connect at once instead of waiting out the timeout. The name lookup before it is not covered (the resolver cannot be
    interrupted); it is bounded by the system resolver's own timeout. On failure the socket is closed and leaves the Stop's list."""
    from src.ingest import register_mailbox_socket, unregister_mailbox_socket

    if timeout is not None and not timeout:
        raise ValueError("Non-blocking socket (timeout=0) is not supported")
    candidates = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not candidates:
        raise OSError(f"getaddrinfo returned no address for {host!r}")

    def discard(sock: socket.socket) -> None:
        unregister_mailbox_socket(sock)
        with contextlib.suppress(Exception):
            sock.close()

    for n, (family, kind, proto, _, address) in enumerate(candidates, 1):
        if _stop_requested():
            raise _MailboxStopped
        sock = None
        try:
            sock = socket.socket(family, kind, proto)  # inside the try: a family this kernel lacks (IPv6 off) moves to the next address
            register_mailbox_socket(sock)
            _connect_watching_stop(sock, address, timeout)
        except OSError:
            if sock is not None:
                discard(sock)
            if n == len(candidates):
                raise  # the last candidate's own error, as it was
            continue  # the next address, as socket.create_connection tries them
        except BaseException:
            if sock is not None:
                discard(sock)  # a Stop (or an interrupt): no further address is tried
            raise
        if sock is not None:
            return sock
    raise AssertionError("unreachable")  # pragma: no cover


class _HandshakeFailed(ssl.SSLError):
    """A TLS handshake that timed out or lost its connection, worded plainly (an ``SSLError`` built from one string prints its args
    tuple, security read B on #1898)."""

    def __str__(self) -> str:
        return str(self.args[0])


def _registered_tls(ctx: ssl.SSLContext, raw: Any, host: str) -> Any:
    """Wrap ``raw`` (already registered for the Stop) in TLS and run the handshake here, registered too, after a second read of the
    switch (R647): no TLS byte goes out after a Stop that landed before it, and a Stop during a stalled handshake reaches it. On any
    failure the socket is closed and the error raised as it was; ``raw`` leaves the Stop's list either way (the wrap detached it)."""
    from src.ingest import register_mailbox_socket, unregister_mailbox_socket

    tls = None
    try:
        try:
            if _stop_requested():
                raise _MailboxStopped
            tls = ctx.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)  # can read already: a reset raises here
            register_mailbox_socket(tls)
            if _stop_requested():
                raise _MailboxStopped
            tls.do_handshake()
        except ssl.SSLError:
            raise
        except OSError as exc:
            # A timeout or a dropped connection during the wrap or the handshake is a TLS failure like any other (security reads on
            # #1898: it surfaced as "_ssl.c:1018: The handshake operation timed out" or "[Errno 104]", with neither the server nor
            # what was not sent). A Stop that shut the socket down still reads as the Stop: every caller reads the switch before
            # mapping an SSLError.
            timed_out = isinstance(exc, TimeoutError)
            raise _HandshakeFailed("the TLS handshake timed out" if timed_out else "the connection closed during the TLS handshake") from None
    except BaseException:
        # A constructor raises before it holds the socket, and a failed STARTTLS leaves the connection's own socket detached, so
        # nothing else would close it.
        unregister_mailbox_socket(tls)
        with contextlib.suppress(Exception):
            (tls or raw).close()
        raise
    finally:
        unregister_mailbox_socket(raw)  # detached by the wrap (or closed above); the TLS socket is the live one now
    return tls


def _upgraded(raw: Any, host: str, port: int) -> Any:
    """The STARTTLS handshake (R651) with the pull's verifying context; a certificate failure is raised as it is (the pull maps it,
    holding the password to scrub with), any other TLS failure is refused here as on a TLS port."""
    try:
        return _registered_tls(_mailbox_tls_context(), raw, host)
    except ssl.SSLCertVerificationError:
        raise
    except ssl.SSLError as exc:
        if _stop_requested():
            raise _MailboxStopped from None
        raise _tls_refusal(host, port, record_text(exc, limit=300), sent="no password sent", hint=_STARTTLS_HINT) from None


def _rebind_reader(conn) -> None:  # type: ignore[no-untyped-def]
    """Read the upgraded socket from here on, with nothing the server sent in plaintext carried past the upgrade (security read A on
    #1898): a fresh reader (``file`` on 3.13; a read-only property over ``_file`` and a ``_readbuf`` on 3.14), an emptied read buffer,
    and no untagged response kept (RFC 3501 6.2.1, the STARTTLS response-injection class)."""
    fresh = conn.sock.makefile("rb")
    if isinstance(getattr(type(conn), "file", None), property):
        conn._file = fresh
    else:
        conn.file = fresh
    if hasattr(conn, "_readbuf"):
        conn._readbuf = []
    if hasattr(conn, "untagged_responses"):
        conn.untagged_responses = {}


def _stop_aware(cls):  # type: ignore[no-untyped-def]
    """``cls`` (an imaplib or poplib class) with its socket registered for the Stop before the TCP connect (R652), and so before any TLS
    handshake and before the greeting is read (R647: ``activate_kill_switch`` shuts it down, so a pull blocked on a stalled server ends at once), and with the one command imaplib
    sends on its OWN -- CAPABILITY, from the constructor when the greeting carries none and from ``login`` when its reply carries none --
    held to the switch like every command this module sends (R640, security read B: a Stop during LOGIN let a CAPABILITY out). Anything
    that is not a class (a test's stand-in) is returned as is."""
    if not isinstance(cls, type):
        return cls

    class _StopAware(cls):  # type: ignore[valid-type,misc]
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            # A constructor that fails after the connect (a refused greeting, a reset, a timeout) leaves the socket registered and,
            # for poplib, open, for as long as the error's traceback lives (security read B on #1898): it is closed and forgotten here.
            try:
                super().__init__(*args, **kwargs)
            except BaseException:
                sock = getattr(self, "sock", None)
                for reader in (getattr(self, "_file", None), self.__dict__.get("file")):
                    with contextlib.suppress(Exception):
                        if reader is not None:
                            reader.close()
                if sock is not None:
                    _forget_socket(sock)
                    with contextlib.suppress(Exception):
                        sock.close()
                raise

        def _create_socket(self, timeout):  # type: ignore[no-untyped-def]
            from src.ingest import register_mailbox_socket

            # The TLS classes' own ``_create_socket`` connects AND completes the TLS handshake before returning, so registering what
            # it returns left a Stop unable to reach a server stalled in the handshake (security read B on #1892). So the plain socket
            # is made here, registered before its TCP connect (R652: a Stop cuts a stalled connect too), and only then wrapped, with
            # the handshake run here after a second read of the switch: no TLS byte goes out after a Stop that landed during the connect.
            ctx = getattr(self, "ssl_context", None) if isinstance(self, imaplib.IMAP4_SSL) else None
            if isinstance(self, poplib.POP3_SSL):
                ctx = getattr(self, "context", None)
            if isinstance(self, imaplib.IMAP4):
                sys.audit("imaplib.open", self, self.host, self.port)  # raised by the IMAP4._create_socket this replaces
            raw = _connect_registered(self.host, self.port, timeout)
            register_mailbox_socket(raw)
            if ctx is None:
                return raw
            return _registered_tls(ctx, raw, self.host)

        def _starttls(self, port: int) -> None:
            """Upgrade a plain-port connection to TLS before any credential (R651), with the pull's verifying context and the same
            Stop registration as a TLS port: the switch is read before each command, and a server that does not offer STARTTLS or
            answers it with anything but OK is refused, never used in plaintext."""
            if _stop_requested():
                raise _MailboxStopped
            if isinstance(self, imaplib.IMAP4):
                if self.state != "NONAUTH":
                    raise _starttls_refusal(self.host, port, "greeted the pull as already logged in (PREAUTH), where no upgrade is possible")
                if "STARTTLS" not in self.capabilities:
                    raise _starttls_refusal(self.host, port, "does not offer STARTTLS")
                # Each refusal below is raised outside the ``except`` it was decided in (R653): raised inside, it would carry
                # imaplib's or poplib's error, the server's line in it, as its ``__context__``, which ``http_detail`` reads.
                why = None
                try:
                    typ, _ = self._simple_command("STARTTLS")
                except _MailboxStopped:
                    raise
                except Exception as exc:  # noqa: BLE001 - imaplib's own classes: abort (the connection was lost), error (a BAD answer)
                    if _stop_requested():
                        raise _MailboxStopped from None  # the Stop shut the socket down while the answer was awaited
                    lost = isinstance(exc, (self.abort, OSError))
                    why = "did not answer STARTTLS (the connection was lost or timed out)" if lost else "refused STARTTLS"
                if why is not None:
                    raise _starttls_refusal(self.host, port, why)
                if typ != "OK":
                    # Fixed words only (R652): the server's reply type is never echoed, since imaplib accepts any run of capitals there.
                    answer = {"NO": "NO", "BAD": "BAD"}.get(typ, "an unexpected reply") if isinstance(typ, str) else "an unexpected reply"
                    raise _starttls_refusal(self.host, port, f"answered STARTTLS with {answer}")
                self.sock = _upgraded(self.sock, self.host, port)  # type: ignore[has-type]
                _rebind_reader(self)
                self._tls_established = True
                self._get_capabilities()  # what the server offered in plaintext is not trusted past the upgrade (RFC 3501 6.2.1)
                return
            why = None
            caps: dict = {}
            try:
                caps = self.capa()
            except poplib.error_proto:
                caps = {}
            except _MailboxStopped:
                raise
            except Exception:  # noqa: BLE001 - a lost connection, a timeout, or a CAPA list poplib cannot parse
                if _stop_requested():
                    raise _MailboxStopped from None
                why = "gave no usable answer to CAPA (the connection was lost or timed out, or the list was malformed)"
            if why is not None:
                raise _starttls_refusal(self.host, port, why)  # outside the except, as for IMAP (R653)
            if "STLS" not in {name.upper() for name in caps}:  # capability names are case-insensitive (RFC 2449)
                raise _starttls_refusal(self.host, port, "does not offer STARTTLS (STLS)")
            if _stop_requested():
                raise _MailboxStopped
            try:
                self._shortcmd("STLS")
            except poplib.error_proto:
                why = "refused STLS"
            except _MailboxStopped:
                raise
            except Exception:  # noqa: BLE001 - a lost connection or a timeout while the answer was awaited
                if _stop_requested():
                    raise _MailboxStopped from None
                why = "did not answer STLS (the connection was lost or timed out)"
            if why is not None:
                raise _starttls_refusal(self.host, port, why)  # outside the except (R653)
            self.sock = _upgraded(self.sock, self.host, port)
            _rebind_reader(self)
            self._tls_established = True

        def _get_capabilities(self):  # type: ignore[no-untyped-def]
            if _stop_requested():
                raise _MailboxStopped
            return super()._get_capabilities()

    return _StopAware


def _upgrade_plain(conn, port: int) -> None:  # type: ignore[no-untyped-def]
    """STARTTLS on a plain-port connection before any credential (R651); one name, so a test's stand-in connection can be upgraded
    by a stand-in."""
    conn._starttls(port)


def _forget_socket(sock) -> None:  # type: ignore[no-untyped-def]
    """The pull is over: its socket leaves the Stop's list (R647). ``sock`` is taken BEFORE the connection is closed, since poplib's
    ``quit()``/``close()`` set ``conn.sock`` to None (security read A on #1892). Never raises."""
    from src.ingest import unregister_mailbox_socket

    with contextlib.suppress(Exception):
        unregister_mailbox_socket(sock)


def _drop_connection(conn, how: str) -> None:  # type: ignore[no-untyped-def]
    """Close a live mailbox connection WITHOUT a protocol command (``how`` is ``shutdown`` for imaplib, ``close`` for poplib).

    A Stop is not the moment to send LOGOUT/QUIT: that is one more write to the provider after the operator went offline. Closing the
    socket ends the session from our side; the server drops it on its own. Never raises.
    """
    with contextlib.suppress(Exception):  # the connection is being abandoned; nothing to report
        if how == "shutdown":
            conn.shutdown()
        else:
            conn.close()


def fetch_imap(
    host: str,
    user: str,
    password: str,
    *,
    folder: str = "INBOX",
    limit: int = 50,
    use_ssl: bool = True,
    port: int = 0,
    conn=None,
) -> MailboxPull:
    """Fetch up to ``limit`` most recent raw messages from a folder.

    ``conn`` may be injected (an imaplib-like object) for testing; otherwise a real
    SSL IMAP connection is opened. AIRPLANE-gated (ruling #11): refuses up front when
    the kill switch is engaged, so an offline call opens NO socket (and even an injected
    ``conn`` is not touched). The session is logged out in a ``finally`` so a fetch error
    never leaks it. The recipient-safe anonymisation happens later, in ``ingest_emails``.
    ``port`` 0 = the protocol default (993 SSL / 143 plain).

    A Stop DURING the pull (R640): the switch is read again before every command (login, select, search) and before every message. Once
    it is engaged, no further command is sent, a connection this function opened is closed without LOGOUT, and the messages already
    fetched are returned with ``stopped`` set. An injected ``conn`` belongs to its caller and is left open.
    """
    _refuse_if_offline()
    raws = MailboxPull()
    # R653: a server error is raised only once outside every ``except`` block, so it carries no ``__context__``: the imaplib or poplib
    # error it replaces holds the server's line, and ``http_detail`` reads the context chain (``from None`` only hides it from a print).
    failure: BaseException | None = None
    own_conn = conn is None
    if own_conn:
        try:
            # imaplib closes its own socket (shutdown, no command) when its constructor raises.
            if use_ssl:
                conn = _stop_aware(imaplib.IMAP4_SSL)(
                    host, port or 993, ssl_context=_mailbox_tls_context(), timeout=MAILBOX_TIMEOUT_S
                )
            else:
                conn = _stop_aware(imaplib.IMAP4)(host, port or 143, timeout=MAILBOX_TIMEOUT_S)
        except _MailboxStopped:
            raws.stopped = True
            return raws
        except ssl.SSLCertVerificationError as exc:
            # R650: the certificate failed its check (a Stop still wins: the refusal is not the Stop's to report).
            if _stop_requested():
                raws.stopped = True
                return raws
            raise _certificate_refusal(host, record_text(exc, password, limit=300)) from None
        except ssl.SSLError as exc:
            # Any other TLS failure on the TLS port (a plain server, an old protocol only): refused as honestly (read B on #1895).
            if _stop_requested():
                raws.stopped = True
                return raws
            if not use_ssl:
                raise
            raise _tls_refusal(host, port or 993, record_text(exc, password, limit=300), sent="no command or password sent") from None
        except (_IMAP_ERROR, UnicodeDecodeError):
            # R653: the greeting or the CAPABILITY reply (imaplib's error quotes the server's line; a byte past ASCII in the capability
            # list fails imaplib's own decode): fixed words, after the Stop.
            if _stop_requested():
                raws.stopped = True
                return raws
            failure = _server_error(host, port or (993 if use_ssl else 143), "greeting")
        except Exception:
            # A Stop while the greeting was awaited shut the socket down (R647): that is the Stop, not a failure.
            if _stop_requested():
                raws.stopped = True
                return raws
            raise
    if failure is not None:
        if _stop_requested():
            raws.stopped = True  # the Stop wins, as in every handler above
            return raws
        raise failure
    step = "greeting"
    try:  # outer: a failure re-raised below waits for the LOGOUT/QUIT in the inner finally, and a Stop that lands during it wins
        try:
            if own_conn:
                if not use_ssl:
                    _upgrade_plain(conn, port or 143)  # R651: never LOGIN in plaintext
                if _stop_requested():
                    raws.stopped = True
                    return raws
                if getattr(conn, "state", "NONAUTH") != "NONAUTH":
                    # PREAUTH on the TLS port: imaplib would refuse LOGIN itself, and "refused the login" would blame the password
                    # (security read B on R653). Nothing is sent; the pull is refused in its own words.
                    raise _server_error(host, port or (993 if use_ssl else 143), "preauth")
                step = "login"
                conn.login(user, password)
            step = "read"
            if _stop_requested():
                raws.stopped = True
                return raws
            conn.select(folder)
            if _stop_requested():
                raws.stopped = True
                return raws
            typ, data = conn.search(None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return raws
            ids = data[0].split()[-max(1, int(limit)):]
            for mid in ids:
                if _stop_requested():
                    raws.stopped = True
                    return raws
                typ, msg_data = conn.fetch(mid, "(RFC822)")
                if typ == "OK" and msg_data and msg_data[0]:
                    raws.append(msg_data[0][1])
            return raws
        except _MailboxStopped:
            # imaplib's own CAPABILITY, refused above: the Stop by its type, so a switch cleared again in between cannot let it out (and
            # LOGOUT with it).
            raws.stopped = True
            return raws
        except ssl.SSLCertVerificationError as exc:
            # R651: the STARTTLS handshake's certificate failed its check (a Stop still wins), before any credential.
            if raws.stopped or _stop_requested():
                raws.stopped = True
                return raws
            failure = _certificate_refusal(host, record_text(exc, password, limit=300), sent="no password sent")
        except (_IMAP_ERROR, UnicodeDecodeError):
            # R653: the server's error reply at any step (or a capability list after STARTTLS that imaplib cannot decode), in fixed words;
            # a Stop still wins and keeps what was fetched.
            if raws.stopped or _stop_requested():
                raws.stopped = True
                return raws
            failure = _server_error(host, port or (993 if use_ssl else 143), step)
        except Exception:
            # A failure that surfaces once the switch is engaged (the connection failing after the Stop) ends the pull as the Stop it
            # follows: what was fetched is kept (R640, security read B), never discarded with an error.
            if raws.stopped or _stop_requested():
                raws.stopped = True
                return raws
            raise
        finally:
            if own_conn:
                sock = getattr(conn, "sock", None)
                if raws.stopped or _stop_requested():
                    _drop_connection(conn, "shutdown")
                else:
                    try:
                        conn.logout()
                    except Exception:  # noqa: BLE001 - logout failure must not mask the result
                        pass
                # Only now: a Stop during the LOGOUT read must still reach the socket (security read B on #1892).
                _forget_socket(sock)
    except Exception:
        # Delta re-read 6 on R653: a STARTTLS or PREAUTH refusal, or any other failure, leaves the inner block only after its
        # LOGOUT/QUIT; a Stop engaged by then ends the pull as the Stop, as everywhere else.
        if raws.stopped or _stop_requested():
            raws.stopped = True
            return raws
        raise
    if failure is not None:
        if raws.stopped or _stop_requested():
            # A Stop that landed after the handler's own check (during the LOGOUT/QUIT, say) still wins (delta re-read 4 on R653), over
            # every held failure.
            raws.stopped = True
            return raws
        raise failure  # after the LOGOUT, outside the handler (R653)
    return raws  # not reached: every other path returned or raised inside the try


def fetch_pop3(
    host: str,
    user: str,
    password: str,
    *,
    limit: int = 50,
    use_ssl: bool = True,
    port: int = 0,
    conn=None,
) -> MailboxPull:
    """Fetch up to ``limit`` most recent raw messages from a POP3 mailbox (ruling #11).

    Same guardrails as :func:`fetch_imap`: AIRPLANE-gated (no socket offline), credentials
    used transiently, quit in a ``finally``. POP3 has no folders; messages are numbered
    1..N (oldest..newest), so the newest ``limit`` are the tail. ``conn`` is injectable.
    ``port`` 0 = the protocol default (995 SSL / 110 plain).

    A Stop DURING the pull (R640): the switch is read again before every command (USER, PASS, LIST) and before every message, exactly
    as in :func:`fetch_imap`; a connection this function opened is then closed without QUIT and what was fetched is returned with
    ``stopped`` set.
    """
    _refuse_if_offline()
    raws = MailboxPull()
    # R653: a server error is raised only once outside every ``except`` block, so it carries no ``__context__``: the imaplib or poplib
    # error it replaces holds the server's line, and ``http_detail`` reads the context chain (``from None`` only hides it from a print).
    failure: BaseException | None = None
    own_conn = conn is None
    if own_conn:
        try:
            # poplib does NOT close its socket when its constructor raises (imaplib does); after a Stop it is already shut down, and
            # it is closed when collected. A TLS socket whose handshake failed is closed by _stop_aware itself.
            if use_ssl:
                conn = _stop_aware(poplib.POP3_SSL)(host, port or 995, timeout=MAILBOX_TIMEOUT_S, context=_mailbox_tls_context())
            else:
                conn = _stop_aware(poplib.POP3)(host, port or 110, timeout=MAILBOX_TIMEOUT_S)
        except _MailboxStopped:
            # The Stop by its type, as in fetch_imap (R652): a Stop read during the connect or the TLS handshake.
            raws.stopped = True
            return raws
        except ssl.SSLCertVerificationError as exc:
            # R650: the certificate failed its check (a Stop still wins: the refusal is not the Stop's to report).
            if _stop_requested():
                raws.stopped = True
                return raws
            raise _certificate_refusal(host, record_text(exc, password, limit=300)) from None
        except ssl.SSLError as exc:
            # As in fetch_imap: any other TLS failure on the TLS port is refused as honestly.
            if _stop_requested():
                raws.stopped = True
                return raws
            if not use_ssl:
                raise
            raise _tls_refusal(host, port or 995, record_text(exc, password, limit=300), sent="no command or password sent") from None
        except poplib.error_proto:
            # R653: poplib's error quotes the server's greeting line: fixed words, after the Stop, as in fetch_imap.
            if _stop_requested():
                raws.stopped = True
                return raws
            failure = _server_error(host, port or (995 if use_ssl else 110), "greeting")
        except Exception:
            # As in fetch_imap: a Stop while the greeting was awaited shut the socket down (R647).
            if _stop_requested():
                raws.stopped = True
                return raws
            raise
    if failure is not None:
        if _stop_requested():
            raws.stopped = True  # the Stop wins, as in every handler above
            return raws
        raise failure
    step = "greeting"
    try:  # outer: a failure re-raised below waits for the LOGOUT/QUIT in the inner finally, and a Stop that lands during it wins
        try:
            if own_conn:
                if not use_ssl:
                    _upgrade_plain(conn, port or 110)  # R651: never USER/PASS in plaintext
                if _stop_requested():
                    raws.stopped = True
                    return raws
                step = "login"
                conn.user(user)
                if _stop_requested():
                    raws.stopped = True
                    return raws
                conn.pass_(password)
            step = "read"
            if _stop_requested():
                raws.stopped = True
                return raws
            count = len(conn.list()[1])
            start = max(1, count - max(1, int(limit)) + 1)
            for i in range(start, count + 1):
                if _stop_requested():
                    raws.stopped = True
                    return raws
                resp, lines, octets = conn.retr(i)
                raws.append(b"\r\n".join(lines))
            return raws
        except _MailboxStopped:
            # A Stop read before the STARTTLS commands (R651): the Stop by its type, as in fetch_imap.
            raws.stopped = True
            return raws
        except ssl.SSLCertVerificationError as exc:
            # R651: the STARTTLS handshake's certificate failed its check (a Stop still wins), before any credential.
            if raws.stopped or _stop_requested():
                raws.stopped = True
                return raws
            failure = _certificate_refusal(host, record_text(exc, password, limit=300), sent="no password sent")
        except poplib.error_proto:
            # R653: as in fetch_imap, the server's error reply at any step in fixed words; a Stop still wins.
            if raws.stopped or _stop_requested():
                raws.stopped = True
                return raws
            failure = _server_error(host, port or (995 if use_ssl else 110), step)
        except Exception:
            # As in fetch_imap: a failure once the switch is engaged keeps what was fetched (R640).
            if raws.stopped or _stop_requested():
                raws.stopped = True
                return raws
            raise
        finally:
            if own_conn:
                sock = getattr(conn, "sock", None)
                if raws.stopped or _stop_requested():
                    _drop_connection(conn, "close")
                else:
                    try:
                        conn.quit()
                    except Exception:  # noqa: BLE001
                        pass
                _forget_socket(sock)  # after QUIT, as in fetch_imap
    except Exception:
        # Delta re-read 6 on R653: a STARTTLS or PREAUTH refusal, or any other failure, leaves the inner block only after its
        # LOGOUT/QUIT; a Stop engaged by then ends the pull as the Stop, as everywhere else.
        if raws.stopped or _stop_requested():
            raws.stopped = True
            return raws
        raise
    if failure is not None:
        if raws.stopped or _stop_requested():
            # A Stop that landed after the handler's own check (during the LOGOUT/QUIT, say) still wins (delta re-read 4 on R653), over
            # every held failure.
            raws.stopped = True
            return raws
        raise failure  # after the QUIT, outside the handler (R653)
    return raws  # not reached: every other path returned or raised inside the try


def fetch_mailbox(protocol: str, host: str, user: str, password: str, **kwargs) -> MailboxPull:
    """Dispatch to :func:`fetch_imap` / :func:`fetch_pop3` by ``protocol`` ("imap"|"pop3")."""
    proto = (protocol or "").strip().lower()
    if proto == "imap":
        return fetch_imap(host, user, password, **kwargs)
    if proto == "pop3":
        kwargs.pop("folder", None)  # POP3 has no folders
        return fetch_pop3(host, user, password, **kwargs)
    raise ValueError(f"unknown mailbox protocol: {protocol!r} (use 'imap' or 'pop3')")



# ---------------------------------------------------------------------------------------- #
# THE WRITE-PATH AUTO-ATTACH (2026-06-15 ruling clause (d); Q1151 = a, 2026-09-16)
# ---------------------------------------------------------------------------------------- #
# Until now every imported newsletter landed in ONE bucket source, so a BBC newsletter sent
# from email.bbc.com had no relationship to the scraped bbc.com. `newsletter_source.py` has
# carried the ruled ladder as a PURE decision since 2026-09-07 and deliberately decided
# nothing on the write path, because the ruling pairs the silent attach with an import UI
# that announces it and an UNDO -- and all three ship together or none do.
#
# WHAT THIS IS NOT. There is no fuzzy matching anywhere in it: `resolve_newsletter_publisher`
# is deterministic or it refuses, and a refusal lands in the bucket exactly as before. "bbc is
# not nbc" is enforced by the resolver, not re-litigated here.


@dataclass
class _AttachDecision:
    """One publisher's resolved destination, reused for every message from that publisher."""

    source_id: int
    via: str | None  # None = the bucket; the undo only ever restores rows with a value


def _attach_target(
    session: Session,
    bucket: Source,
    parsed: ParsedEmail,
    cache: dict[tuple[str | None, str | None], _AttachDecision],
) -> _AttachDecision:
    """Where should THIS message be filed, and did the app decide it?

    CACHED PER PUBLISHER, and that is a correctness requirement rather than a nicety: the
    resolver compares ``lower(Source.domain)`` (deliberately, so a source added as
    ``Example.COM`` still matches), which SQLite cannot serve from an index, so it scans the
    sources table. The module's own docstring flags this for "a future write-path wiring that
    runs this per message" -- this is that wiring, and a 5,000-message import would otherwise
    perform 5,000 scans to answer at most a few dozen distinct questions.

    THE CACHE KEY IS THE RESOLVER'S OWN INPUT SET, not the sender: on a platform host the
    List-Id selects the PUBLICATION, so two messages sharing substack.com are two different
    publishers and one cache entry for both would assert the very merge the refusal branch
    exists to prevent. Everywhere else `publisher_key` ignores the List-Id and the key
    collapses back to the domain.
    """
    from src.ingest.newsletter_source import (
        _platform_for,
        resolve_newsletter_publisher,
        sender_domain,
    )

    dom = sender_domain(parsed.from_addr)
    # list_id_parsed, never list_id: what `parse_email` stores is the already-PARSED bare
    # identifier, and `publisher_key`'s `list_id` parameter would parse a raw header a second
    # time, get None, and drop silently to the refusal branch (the recorded 2026-09-10 trap).
    lid = (parsed.list_id or None) if (dom and _platform_for(dom)) else None
    key = (dom, lid)
    hit = cache.get(key)
    if hit is not None:
        return hit

    res = resolve_newsletter_publisher(
        session, parsed.from_addr, list_id_parsed=lid
    )
    if res.action in ("attach-exact", "attach-alias") and res.source_id is not None:
        decision = _AttachDecision(res.source_id, f"{res.action}:{res.basis}")
    elif res.action == "new-email-source" and res.key:
        # The ladder's fourth rung, verbatim: "else a NEW, DISABLED email source". DISABLED
        # matters -- the scheduler must never start fetching a domain because a newsletter
        # from it was imported; arriving by email is not consent to scrape the website.
        src = Source(
            name=res.key,
            domain=res.key,
            enabled=False,
            source_type=_NEWSLETTER_SOURCE_TYPE,
        )
        session.add(src)
        # flush, never commit: the caller owns the transaction and batches its commits, so a
        # batch that rolls back must take its newly-created sources with it. An id is all we
        # need here and flush gives us one.
        session.flush()
        decision = _AttachDecision(int(src.id), f"{res.action}:{res.basis}")
    else:
        # Refused, or resolved to something with no id we can trust. The bucket, and NO
        # provenance value -- the app did not move this article, so the undo must not either.
        decision = _AttachDecision(int(bucket.id), None)
    cache[key] = decision
    return decision


def _email_article(
    source: Source, parsed: ParsedEmail, content_hash: str, canonical: str,
    *, attached_via: str | None = None,
) -> Article:
    now = datetime.now(UTC)
    # Sending mail-server IP (recipient-safe, deduced) → the same server_ip columns
    # web articles use, so newsletters surface on the ooMap "Server IPs" layer and
    # geolocate through the offline DB-IP lookup. Reason is stored either way so a
    # missing IP is honest (never a guess); observed-at is stamped only on a hit.
    return Article(
        url=canonical,
        canonical_url=canonical,
        source_id=source.id,
        title=parsed.subject,
        content=parsed.body_text,
        published_at=parsed.date,
        author=parsed.from_addr,
        hash=content_hash,
        word_count=len(parsed.body_text.split()),
        server_ip=parsed.sender_ip,
        ip_observed_at=now if parsed.sender_ip else None,
        server_ip_reason=(
            "sender mail-server IP from the .eml Received chain (deduced; may be a relay)"
            if parsed.sender_ip
            else (parsed.sender_ip_reason or "no sender IP in the .eml")
        ),
        # The List-Id, kept as provenance (see the column's note in models.py). Absent
        # header -> NULL: an absence, never an invented identifier, exactly as
        # ``parse_list_id`` already refuses to read the free-text phrase as one.
        newsletter_list_id=parsed.list_id,
        # The auto-attach record (Q1151). None = the app did not move this article, which
        # is what makes the undo reverse exactly its own decisions and nothing else.
        newsletter_attached_via=attached_via,
        created_at=now,
        updated_at=now,
    )


# Guard against a pathological link-farm newsletter (mirrors pipeline.py's cap on
# the web-ingest side -- see ``_maybe_index_links``).
_MAX_EMAIL_LINKS = 300


def _email_link_rows(links: list[SanitizedLink]) -> list[dict]:
    """Sanitised body links -> pre-filtered/deduped/capped dicts for ``_link_rows``.

    Ruling #1 (SOURCE-MANAGEMENT ASKS, newsletter links -> new sources): only a
    FULLY-RECOVERED destination may seed a source. A tracker-wrapped link whose true
    destination could not be resolved server-side comes back from the sanitiser with
    ``tracker_wrapped=True`` and ``url`` set to the bare wrapper ``scheme://host`` --
    that is excluded here, before a row is ever built, so it can never be mistaken
    for (or promoted as) the real destination.
    """
    from src.analytics.link_reading import READ_BY_BOTH
    from src.services.link_analyzer import LinkExtractor

    normalize = LinkExtractor().normalize_url
    seen: set[str] = set()
    out: list[dict] = []
    for link in links:
        if link.tracker_wrapped:
            continue  # wrapper-domain-only -- must never seed a source
        nu = normalize(link.url)
        if not nu or nu in seen:
            continue
        seen.add(nu)
        out.append(
            {
                "url": link.url,
                "normalized_url": nu,
                "link_text": link.text,
                "position": link.position,
                # The sanitiser reads every link of the message, so there is no old way that finds fewer (row 1696).
                "classification": READ_BY_BOTH,
            }
        )
        if len(out) >= _MAX_EMAIL_LINKS:
            break
    return out


def _maybe_index_email_links(session: Session, article_id: int, links: list[SanitizedLink]) -> None:
    """Best-effort: turn one newsletter's RECOVERED sanitised links into
    ``article_links`` rows, mirroring the web-ingest pattern
    (``src.ingest.pipeline._maybe_index_links`` / ``src.ingest.batch._link_rows``) so
    the citation-discovery channel (``src.discovery.channels.citation_channel``) and
    the manual ``promote_cited_sources`` endpoint pick newsletters up with ZERO
    further change on their side -- both already read ``article_links`` generically.
    Fail-open like keyword indexing: a link-extraction hiccup must never break
    ingestion. Disable with ``OO_NO_INDEX=1``.
    """
    import os

    if os.getenv("OO_NO_INDEX") == "1" or not links:
        return
    try:
        from src.ingest.batch import _link_rows

        def _work() -> None:
            # Rebuilt inside the retry's work callable, like the web-ingest paths:
            # a rollback on a transient lock expunges pending objects, so the rows
            # must be fresh each attempt.
            rows = _link_rows(article_id, _email_link_rows(links))
            if rows:
                session.add_all(rows)
                session.commit()

        run_write_with_retry(_work, session=session, label=f"index_email_links[{article_id}]")
    except Exception as exc:  # noqa: BLE001 - link indexing is auxiliary; never fail ingestion
        session.rollback()
        log_failure(_LOG, "newsletter link indexing failed", exc, level=logging.WARNING)


def _is_integrity_error(exc: BaseException) -> bool:
    """True iff ``exc`` (or a wrapped cause/context) is a UNIQUE/FK/NOT-NULL violation.

    Audit finding 2026-07-17: on the ENCRYPTED (sqlcipher3) store a unique-constraint
    collision can surface as a RAW ``sqlcipher3``/``sqlite3`` ``IntegrityError`` that
    SQLAlchemy does NOT wrap as ``sqlalchemy.exc.IntegrityError`` -- the exact
    cross-driver class divergence ``src/database/write.py``'s ``is_locked_error`` and
    ``src/backup/merge.py``'s ``_db_integrity_error_types`` already had to fix
    (field log 2026-07-14 "297 fetched articles left unindexed"; field bug
    2026-07-16). A narrow ``except IntegrityError`` here silently never matches on
    the encrypted default store, letting a genuine (and expected -- a benign
    same-hash duplicate) collision escape as an unhandled exception that aborts
    the WHOLE import batch instead of being counted as a duplicate.
    """
    import sqlite3

    import sqlalchemy.exc

    types: list[type] = [sqlalchemy.exc.IntegrityError, sqlite3.IntegrityError]
    try:
        from sqlcipher3.dbapi2 import IntegrityError as _SqlcipherIntegrityError

        types.append(_SqlcipherIntegrityError)
    except Exception:  # noqa: BLE001 - sqlcipher3 absent in a core install -> stdlib path only
        pass
    for e in (exc, exc.__cause__, exc.__context__):
        if e is not None and isinstance(e, tuple(types)):
            return True
    return False


def ingest_emails(
    session: Session, source: Source, raw_messages: list[bytes], *, commit_batch: int | None = None
) -> dict[str, int]:
    """Parse and store raw emails as Article rows, deduplicated by content hash.

    Emails are anonymised at ingest (recipient never stored, recipient echoes
    redacted, links de-tracked). The tally surfaces what anonymisation did so the
    caller can show the user honest counts.

    PERFORMANCE (field test 2026-06-20: a 20 GB+ folder is slow while hardware idles):
    commits are BATCHED (every ``commit_batch`` rows, default ``OO_EMAIL_COMMIT_BATCH``
    = 200) instead of one fsync per message — the .eml import is fsync/SQLCipher-codec
    bound, not CPU bound. Correctness is preserved: messages are deduped against the DB
    AND within the uncommitted batch, and if a batch commit ever races a unique-index
    collision the batch is REDONE one message at a time, so a single conflict never
    drops the rest (no data loss — the maintainer's standing rule).
    """
    import os

    if commit_batch is None:
        try:
            commit_batch = int(os.getenv("OO_EMAIL_COMMIT_BATCH", "200"))
        except ValueError:
            commit_batch = 200
    commit_batch = max(1, commit_batch)

    tally = {
        "stored": 0,
        "duplicate": 0,
        "empty": 0,
        "errors": 0,
        "recipient_redactions": 0,
        "tracker_params_stripped": 0,
        "trackers_flagged": 0,
        # Q1151: what the auto-attach DID, so the import UI can announce it rather than
        # move the user's articles silently. Counted on the message, not on the cache, so
        # ten messages from one publisher count ten times -- the user asks "where did my
        # articles go", never "how many distinct decisions were taken".
        "attached_existing": 0,   # a deterministic eTLD+1 or alias hit on a source you have
        "attached_new_source": 0, # the ladder's 4th rung: a NEW, DISABLED email source
        "attach_refused": 0,      # stayed in the bucket; a gap, never a guess
    }
    # publisher -> destination, resolved once per publisher per import (see _attach_target).
    attach_cache: dict[tuple[str | None, str | None], _AttachDecision] = {}
    _ACTION_TALLY = {
        "attach-exact": "attached_existing",
        "attach-alias": "attached_existing",
        "new-email-source": "attached_new_source",
    }

    def _place(parsed: ParsedEmail) -> tuple[Source, str | None]:
        """Resolve THIS message's destination Source. Counting happens after a successful store.

        A cached id that no longer resolves falls back to the BUCKET *with no provenance
        value* rather than to the bucket while still claiming an attach. The two halves have
        to move together: `newsletter_attached_via` is what the undo trusts to say "the app
        put this here", and a value beside a placement the app did not make would have the
        undo move an article it never touched.
        """
        d = _attach_target(session, source, parsed, attach_cache)
        if d.source_id == source.id:
            return source, d.via
        got = session.get(Source, d.source_id)
        if got is None or is_a_stand_in_source(got):
            # A stand-in (the place-holder a salvage copy writes at a lost id) is no publisher: a newsletter filed under it would be hidden
            # from every reader that leaves the stand-in out, so it stays in the bucket as a refused attach, a gap and never a guess.
            return source, None
        return got, d.via

    def _count_placement(via: str | None) -> None:
        """Raise the attach counter for one article that is now COMMITTED.

        Deliberately not called at placement time: a batch that fails its commit is redone
        one message at a time, re-placing every message in it, and a counter raised at
        placement would count those twice. Counting on the commit also makes the three
        attach figures sum to ``stored`` by construction -- the property the import UI
        shows the user.
        """
        tally[_ACTION_TALLY.get((via or "").split(":")[0], "attach_refused")] += 1
    # Added-but-not-yet-committed: (article, parsed, hash, canonical) — kept so a batch
    # that fails on commit can be re-applied one message at a time without re-parsing,
    # and so a successful flush can link-index each article by its post-commit id.
    pending: list[tuple[Article, ParsedEmail, str, str]] = []
    # In-batch dedup keyed on the ACTUAL unique column. `articles.hash` is the ONLY
    # UNIQUE constraint (canonical_url is NOT unique), so two emails with the SAME body
    # but DIFFERENT Message-IDs share a content_hash and MUST dedup on the hash ALONE.
    # The old (hash, canonical) tuple key let such a pair into one uncommitted batch and
    # collide at flush on `UNIQUE articles.hash`; under the continuously-running scraper's
    # writer contention that collision escaped as an unhandled 500, failing the WHOLE
    # import (field test 2026-06-24: a 5 GB folder of repeated .eml). We still track the
    # canonical so a repeated canonical within a batch dedups too (a harmless nicety).
    pending_hashes: set[str] = set()
    pending_canon: set[str] = set()

    def _exists(content_hash: str, canonical: str) -> bool:
        return (
            session.query(Article.id)
            .filter((Article.hash == content_hash) | (Article.canonical_url == canonical))
            .first()
            is not None
        )

    def _commit_one(parsed: ParsedEmail, content_hash: str, canonical: str) -> None:
        # The safe per-message path used on a batch-commit collision: re-check (the batch
        # rolled back; a concurrent writer may have inserted), then commit. A transient
        # lock RETRIES (never drops fetched data — the no-data-loss rule); a genuine
        # duplicate is counted; an exhausted lock is logged + counted, NEVER raised, so a
        # single message can neither abort the import nor escape as an unhandled 500.
        if _exists(content_hash, canonical):
            tally["duplicate"] += 1
            return

        holder: dict = {}

        def _work() -> None:
            # Re-resolved here rather than carried in: this path runs after a rollback, and a
            # source the rolled-back batch had FLUSHED no longer exists. The cache is
            # repopulated by the same call, so a re-created publisher source is reused for the
            # rest of the retry rather than created once per message.
            target, via = _place(parsed)
            a = _email_article(target, parsed, content_hash, canonical, attached_via=via)
            session.add(a)
            session.commit()
            holder["article"] = a

        try:
            run_write_with_retry(_work, session=session, label="newsletter import")
            tally["stored"] += 1
            _count_placement(holder["article"].newsletter_attached_via)
            _maybe_index_email_links(session, holder["article"].id, parsed.links)
        except Exception as exc:  # noqa: BLE001 - is_locked_error/_is_integrity_error are the
            # precise, cross-driver-aware discriminators (see _is_integrity_error's docstring);
            # anything neither of them recognises is a genuinely unexpected failure and must
            # still surface loudly, never be silently swallowed as a miscounted duplicate.
            session.rollback()
            if is_locked_error(exc):
                tally["errors"] += 1
                _LOG.warning("newsletter import: a message could not be stored (db locked); skipped")
            elif _is_integrity_error(exc):
                tally["duplicate"] += 1
            else:
                raise

    def _flush() -> None:
        if not pending:
            return
        try:
            session.commit()
            tally["stored"] += len(pending)
            for article, parsed, _h, _canon in pending:
                _count_placement(article.newsletter_attached_via)
                _maybe_index_email_links(session, article.id, parsed.links)
        except Exception as exc:  # noqa: BLE001 - same discriminated dispatch as _commit_one
            if not (is_locked_error(exc) or _is_integrity_error(exc)):
                session.rollback()
                raise
            # A unique-index collision the in-batch/DB dedup didn't catch, or a transient
            # lock: redo this batch one message at a time so a single collision/lock never
            # drops its batch-mates and never escapes as an unhandled error.
            session.rollback()
            # The rollback took any publisher Source this batch had FLUSHED with it, so every
            # cached id may now dangle. Dropping the cache costs one resolve per publisher on
            # the retry; keeping it would attach articles to source ids that no longer exist.
            attach_cache.clear()
            for _article, parsed, h, canon in pending:
                _commit_one(parsed, h, canon)
        pending.clear()
        pending_hashes.clear()
        pending_canon.clear()

    for raw in raw_messages:
        parsed = parse_email(raw)
        tally["recipient_redactions"] += parsed.redactions
        tally["tracker_params_stripped"] += parsed.sanitize.params_stripped
        tally["trackers_flagged"] += parsed.sanitize.trackers_wrapped
        if not parsed.body_text:
            tally["empty"] += 1
            continue
        content_hash = generate_content_hash(parsed.body_text)
        canonical = f"{EMAIL_CANONICAL_PREFIX}{parsed.message_id}"
        # In-batch dedup on the unique column (hash) + the canonical (nicety): two
        # identical-body messages in the SAME uncommitted batch would collide on
        # `UNIQUE articles.hash` at flush — count the later one a duplicate now.
        if (
            content_hash in pending_hashes
            or canonical in pending_canon
            or _exists(content_hash, canonical)
        ):
            tally["duplicate"] += 1
            continue
        target, via = _place(parsed)
        article = _email_article(target, parsed, content_hash, canonical, attached_via=via)
        session.add(article)
        pending.append((article, parsed, content_hash, canonical))
        pending_hashes.add(content_hash)
        pending_canon.add(canonical)
        if len(pending) >= commit_batch:
            _flush()
    _flush()
    return tally


def ingest_eml_files(session: Session, source: Source, paths) -> dict[str, int]:
    """Read ``.eml`` files from local disk and ingest them as Articles.

    Local files only -- this opens no network connection. Unreadable files are
    skipped; duplicate paths (e.g. a case-insensitive filesystem yielding the
    same file as ``.eml`` and ``.EML``) are read once.
    """
    raws: list[bytes] = []
    seen: set[object] = set()
    for p in paths:
        path = Path(p)
        try:
            key: object = path.resolve()
        except OSError:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        try:
            raws.append(path.read_bytes())
        except OSError:
            continue
    return ingest_emails(session, source, raws)


def ingest_eml_directory(
    session: Session, source: Source, directory, *, recursive: bool = True
) -> dict[str, int]:
    """Ingest every ``.eml`` file under ``directory`` (recursively by default)."""
    root = Path(directory)
    pattern = "**/*.eml" if recursive else "*.eml"
    paths = sorted(root.glob(pattern)) + sorted(root.glob(pattern[:-4] + ".EML"))
    return ingest_eml_files(session, source, paths)


# The two dedicated, FILTERABLE newsletter provenance buckets: locally-imported
# .eml files and live IMAP/POP3 mailbox pulls. The single source of truth for
# "which sources hold imported newsletters" — reused by the backup snapshot filter
# (src.backup.artifact) and the live-remove maintenance action below.
NEWSLETTER_SOURCE_DOMAINS: tuple[str, ...] = (
    "newsletters.import.local",
    "mailbox.import.local",
)


#: Every article the newsletter import stores has ``canonical_url = "imap:<message id>"`` (``ingest_emails`` below, since the
#: first version of that import; a merge carries the column as it is), and that import is the only writer of
#: ``newsletter_attached_via``. So every attached article sits inside one range of the EXISTING ``idx_article_canonical_url``
#: (rows 788, 797): ``EMAIL_CANONICAL_LO <= canonical_url < EMAIL_CANONICAL_HI`` is exactly "starts with imap:", byte for byte.
EMAIL_CANONICAL_PREFIX = "imap:"
EMAIL_CANONICAL_LO = EMAIL_CANONICAL_PREFIX
EMAIL_CANONICAL_HI = "imap;"  # the next string after every "imap:..." (";" follows ":")


def attached_newsletter_clause() -> ColumnElement[bool]:
    """The articles the attach moved (``newsletter_attached_via IS NOT NULL``), found through the canonical-URL index.

    Row 797. ``newsletter_attached_via`` has no index, so a filter on it alone walks every article row, each carrying its
    text (384 s for the imported-newsletter count in a field bundle). The range of ``idx_article_canonical_url`` that holds
    the imported e-mails bounds the read to them; the column is then read on those rows only. A partial index on the column
    is a first-schema-bump item, not this.

    LIMIT, stated (the same as row 788's summary): an article carrying ``newsletter_attached_via`` whose canonical URL does
    not start with ``imap:`` is not found. Nothing in the tree writes such a row; ``tests/test_newsletter_ids_range_row797.py``
    and ``tests/test_newsletter_attach_summary_row788.py`` hold the import to it.
    """
    return and_(
        Article.canonical_url >= EMAIL_CANONICAL_LO,
        Article.canonical_url < EMAIL_CANONICAL_HI,
        Article.newsletter_attached_via.isnot(None),
    )


def _newsletter_article_ids(session: Session) -> list[int]:
    """Live ids of every article that ARRIVED as an imported newsletter, ascending.

    TWO CLAUSES SINCE THE AUTO-ATTACH (Q1151), and the second one is the whole point. Before
    it, "an imported newsletter" and "an article in a newsletter bucket source" were the same
    set, so every reader could ask about the SOURCE. The attach breaks that: a newsletter
    filed under ``bbc.com`` is still a newsletter, and a definition that only knows about the
    bucket would quietly stop counting it -- which would make "Remove imported newsletters"
    leave some behind while promising it removed every one.

    ``newsletter_attached_via IS NOT NULL`` is exactly the set the app moved, so the union is
    the true arrival set with no double counting and no guessing: nothing else in the tree
    writes that column.

    Row 797: two index reads, joined here. The bucket articles come from ``idx_article_source_id``; the attached ones from
    the e-mail range of ``idx_article_canonical_url`` (:func:`attached_newsletter_clause`, with its stated limit). One
    statement with ``OR`` would put the unindexed column beside the indexed one and walk the table again.
    """
    src_ids = [
        s for (s,) in session.query(Source.id).filter(Source.domain.in_(NEWSLETTER_SOURCE_DOMAINS))
    ]
    found = {int(a) for (a,) in session.query(Article.id).filter(attached_newsletter_clause())}
    if src_ids:
        found.update(int(a) for (a,) in session.query(Article.id).filter(Article.source_id.in_(src_ids)))
    return sorted(found)


#: Row 1081 (R1040): said, with nothing removed, when another part of a split library holds imported newsletters (or a part
#: could not be read): the removal reaches the main part only, so it never removes some and says it removed every one.
NEWSLETTERS_IN_PARTS = (
    "Some imported newsletters are in other parts of your library, which this removal cannot reach yet, or a part could not "
    "be read. Nothing was removed."
)


def newsletters_in_parts(session: Session) -> bool:
    """Row 1081 (R1040): whether any part of a split library other than the main file holds an imported newsletter. True also
    when a part is not open or cannot be read (fail closed). False for a library in one file."""
    from src.analytics.split_gate import library_is_split
    from src.database import segment_open, segment_search

    if not library_is_split():
        return False
    from src.database import segment_write

    if segment_write._BULK_LOADING:
        return True  # row 1084: a part being loaded is not readable yet and may hold one: refuse rather than miss it
    s = segment_search.active()
    if s is None:
        return True
    # Row 1084 (reader C, #2700): a part an import has just sealed is in the folder before the set is reopened; one this set
    # does not hold is unread, so it counts as holding one.
    on_disk = segment_open.segment_file_numbers()
    if on_disk is None or not on_disk <= {int(seg.seg_no) for seg in s.segments}:
        return True
    src_ids = [int(x) for (x,) in session.query(Source.id).filter(Source.domain.in_(NEWSLETTER_SOURCE_DOMAINS))]
    return any(_part_holds_newsletters(s, seg.seg_no, src_ids) for seg in s.segments)


def _part_holds_newsletters(seg_set: Any, seg_no: int, src_ids: list[int]) -> bool:
    marks = ",".join("?" * len(src_ids))
    try:
        with seg_set.borrow(seg_no) as con:
            if con is None:
                return True
            row = con.execute(
                "SELECT 1 FROM articles WHERE canonical_url >= ? AND canonical_url < ? AND newsletter_attached_via IS NOT NULL"  # nosec B608 # only ?-placeholders
                + (f" UNION ALL SELECT 1 FROM articles WHERE source_id IN ({marks})" if src_ids else "") + " LIMIT 1",  # nosec B608 # only ?-placeholders
                (EMAIL_CANONICAL_LO, EMAIL_CANONICAL_HI, *src_ids),
            ).fetchone()
            return row is not None
    except Exception as exc:  # noqa: BLE001 - a part that cannot be read refuses the removal
        log_failure(_LOG, "a library part could not be checked for imported newsletters", exc, level=logging.DEBUG)
        return True


def count_imported_newsletters(session: Session) -> int:
    """How many imported-newsletter articles the live corpus holds (for the confirm)."""
    return len(_newsletter_article_ids(session))


# Article ids per statement AND per hold of the gate in the removal below; under SQLite's 999-variable cap.
_NEWSLETTER_DELETE_CHUNK = 900


def newsletter_removal_stopped_text(removed: int, total: int, *, counts_refreshed: bool) -> str:
    """The fixed words a removal that failed partway answers with: how many of the articles it found are removed and how many
    are left, and whether the counts were refreshed. Built from the counts only, never from the failure's text."""
    if removed <= 0:
        return (
            f"The removal stopped before it removed any of the {total} imported newsletter articles; all of them are still in "
            "your corpus. Run the removal again."
        )
    left = total - removed
    words = (
        f"The removal stopped after removing {removed} of the {total} imported newsletter articles; the other {left} "
        f"{'is' if left == 1 else 'are'} still in your corpus. Run the removal again to remove "
        f"{'it' if left == 1 else 'them'}."
    )
    if not counts_refreshed:
        words += " Until then, some keyword and source counts may read high."
    return words


#: What the removal's answer says when every article is removed but the counters after it could not be refreshed.
NEWSLETTER_COUNTS_NOT_REFRESHED = (
    "The keyword and source counts could not be refreshed after the removal, so some may read high until the app "
    "reconciles them again."
)


class NewsletterRemovalStopped(RuntimeError):
    """A removal of imported newsletters that failed partway (queue item 58): ``removed`` of the ``total`` articles it found are
    gone, in whole chunks each committed with its epoch bump, and the others are untouched, so running it again finds exactly
    those. Its words are :func:`newsletter_removal_stopped_text`; the failure itself was logged, scrubbed, where it happened,
    and is not chained here."""

    def __init__(self, removed: int, total: int, *, counts_refreshed: bool) -> None:
        self.removed = removed
        self.total = total
        self.counts_refreshed = counts_refreshed
        super().__init__(newsletter_removal_stopped_text(removed, total, counts_refreshed=counts_refreshed))


def _refresh_counts_after_removal(session: Session) -> bool:
    """Repair the denormalised counters a removal left stale; False (logged) when that failed. The bulk delete did not go through
    ``index_article``, so ``Keyword.mention_count``/``article_count`` and the per-source article counter still count the removed
    articles until this runs."""
    from src.analytics.store import backfill_keyword_counters, reconcile_source_counters

    try:
        backfill_keyword_counters(session)
        # S6: the per-source article counter is stale too (a bulk delete removed articles) --
        # reconcile it so source_io/sources reads a correct count immediately.
        reconcile_source_counters(session)
    except Exception as exc:  # noqa: BLE001 - the articles are already removed; the answer says the counts were not refreshed
        with contextlib.suppress(Exception):
            session.rollback()
        log_failure(_LOG, "imported-newsletter removal: the keyword and source counts were not refreshed", exc, level=logging.WARNING)
        return False
    return True


def delete_imported_newsletters(session: Session) -> dict:
    """Remove imported-newsletter articles from the LIVE corpus (the "replace the faulty
    ones" loop).

    Restore is additive-only, so excluding newsletters from a *backup* never purges the
    *live* corpus — this is the action that does. It deletes the .eml + mailbox source
    articles AND every dependent row (any mapped table with an ``article_id`` column —
    every FK to ``articles.id`` uses that name), then reconciles the denormalised keyword
    counters so trending/top stay exact (the bulk DELETE bypasses ``index_article``'s
    per-article counter maintenance). The empty source rows are LEFT, so a future clean
    re-import re-attaches to them. The article DELETE fires the ``article_fts_ad`` trigger,
    so the search index is cleaned automatically.

    Reversible only via a prior backup (the caller nudges "back up first"). Counts only;
    takes the single-writer gate so it never races a scrape/import write.

    Each chunk moves the keyword counters by its own mentions in its own transaction (row 429), so a removal that stops between two
    chunks (the process ends) has removed the earlier chunks whole with their keyword counters right; the per-source article counter
    stays stale until the removal is run again, which finds the articles that are left. The whole refresh afterwards stays as the repair
    of any drift older than the removal.
    A chunk that FAILS (a delete, or its strict epoch bump) is rolled back, the counters are refreshed for the chunks already
    removed, and :class:`NewsletterRemovalStopped` is raised with the counts, in fixed words (queue item 58): the route answers
    with those words, never a bare 500. The counters failing after every chunk is removed is said in the answer
    (``counts_refreshed``), not raised: the removal itself is done.
    """
    from src.analytics.corpus_epoch import bump_corpus_epoch
    from src.analytics.store import remove_deleted_articles_from_keyword_counters
    from src.database.models import Base
    from src.database.writer import connection_first, write_lock

    art_ids = _newsletter_article_ids(session)
    if not art_ids:
        return {"removed_articles": 0, "domains": list(NEWSLETTER_SOURCE_DOMAINS)}

    dep_tables = [
        t
        for t in Base.metadata.sorted_tables
        if t.name != "articles" and "article_id" in t.columns
    ]
    # `__table__` is typed FromClause on the declarative base (a class may map to
    # any selectable); this one is a real Table, which is what carries .delete().
    articles_tbl = cast(Table, Article.__table__)
    # One hold of the gate and one commit PER CHUNK (2026-10-16, write-gate holds). The first version took the gate once around every chunk
    # and committed at the end, so a writer waited for the removal of every newsletter article and every row that hangs off it (dozens of
    # dependent tables each) before it could run. A chunk is a complete unit (its dependents, then its articles, in one transaction), and
    # the ids were read before the first chunk, so a pass that stops between two chunks leaves earlier chunks gone and later ones whole,
    # and running the removal again finds exactly the ones left.
    total = len(art_ids)
    removed = 0
    for lo in range(0, total, _NEWSLETTER_DELETE_CHUNK):
        chunk = art_ids[lo : lo + _NEWSLETTER_DELETE_CHUNK]
        failed = False
        try:
            connection_first(session)  # the last chunk's commit gave the connection back: check one out BEFORE the gate
            with write_lock():
                # Row 429: the chunk's mentions leave the keyword counters in the chunk's own transaction, read before they are
                # deleted, so a removal that stops between two chunks leaves every committed chunk's counters right, and a
                # failed chunk rolls its counter move back with its delete.
                remove_deleted_articles_from_keyword_counters(session, chunk)
                for t in dep_tables:
                    session.execute(t.delete().where(t.c.article_id.in_(chunk)))
                session.execute(articles_tbl.delete().where(articles_tbl.c.id.in_(chunk)))
                # Each chunk's deletes commit WITH an epoch bump (the bump commits them), strictly: the columnar rollup merges new
                # rows by id and would keep counting the removed mentions, and a removal that stops between two chunks must not
                # leave a committed chunk the epoch never saw. A failed bump rolls the chunk back and raises.
                bump_corpus_epoch(session, reason="delete_imported_newsletters", strict=True)
        except Exception as exc:  # noqa: BLE001 - any failure of a chunk is answered in the removal's own words below
            with contextlib.suppress(Exception):
                session.rollback()  # a failed delete left its statements pending; a failed bump already rolled back
            log_failure(_LOG, f"imported-newsletter removal stopped after removing {removed} of {total} articles", exc)
            failed = True
        if failed:
            # Raised outside the handler, so the failure (a driver's error, perhaps) is not chained to the words the route answers with.
            refreshed = _refresh_counts_after_removal(session) if removed else True
            raise NewsletterRemovalStopped(removed, total, counts_refreshed=refreshed)
        removed += len(chunk)

    refreshed = _refresh_counts_after_removal(session)
    out: dict[str, Any] = {
        "removed_articles": total,
        "domains": list(NEWSLETTER_SOURCE_DOMAINS),
        "counts_refreshed": refreshed,
    }
    if not refreshed:
        out["note"] = NEWSLETTER_COUNTS_NOT_REFRESHED
    return out
