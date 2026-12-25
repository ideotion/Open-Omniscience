"""Rows 1034 (R1026, R1032) and 1078 (R1037): the per-start token every state-changing request carries.

Row 1078 (R1037): every POST, PUT, PATCH and DELETE, on every route, must carry this token in the ``X-OO-Action-Token``
header (``csrf_and_security_headers`` in src/api/main.py refuses one that does not, before any route runs, so a new route
cannot skip it: tests/test_action_token_every_route_row1078.py). The app's pages add it to their own requests through
/static/oo-token.js; a program on this computer reads it from ``GET /api/legal/action-token`` first (docs/QUICKSTART.md).
The rest of this docstring is row 1034's stronger rule for the three wipe actions, which ALSO require an Origin.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Declining the legal documents, the panic wipe and the uninstall destroy the app's data and keys, and all three answer while an
encrypted store is LOCKED (R1032: a locked app can still be wiped without its passphrase, as a seized-machine owner may need).
So they need more than the Origin check every state-changing call passes, which lets a client that sends no Origin through:

* the request must CARRY an Origin, and it must name this server (``_foreign_origin``), and
* the ``X-OO-Action-Token`` header must hold this token, made fresh at each start and handed out only by
  ``GET /api/legal/action-token`` (and the documents payload the first-launch page already reads).

A page on another origin cannot read that answer: both GETs refuse a request from another site or origin
(``src.api.cross_site.refuse_cross_site_get``, row 1078), and CORS would leave the answer unreadable besides; even with the token its POST is refused, because its Origin is not this
server's, and the custom header makes the attempt preflight, which does not allow the header. A local program that is not a
browser can send any Origin and read the token: that is outside what this check is for (such a program can already remove the
files itself).

The token is never put in a URL (it travels in a header), never logged and never written to a diagnostics bundle: nothing but
this module and the answers of ``GET /api/legal/action-token`` and ``GET /api/legal/documents`` reads ``_TOKEN``
(tests/test_wipe_while_locked_row1034.py pins that).
"""

from __future__ import annotations

import hmac
import secrets

from fastapi import HTTPException, Request

ACTION_TOKEN_HEADER = "X-OO-Action-Token"
_TOKEN = secrets.token_urlsafe(32)
#: Row 1127: the very words of the page's locale key, so a page that shows it translates it (app-core.js ooServerText).
REFUSED = "This action is accepted only from the app's own page; reload the page and try again."


def token() -> str:
    """The token this process hands to its own pages."""
    return _TOKEN


def from_this_page(request: Request) -> bool:
    """An Origin naming this server, and the token this process handed out."""
    from src.api.main import _foreign_origin

    sent = request.headers.get("origin")
    if sent is None or _foreign_origin(request, sent):
        return False
    given = request.headers.get(ACTION_TOKEN_HEADER, "")
    return hmac.compare_digest(given.encode("utf-8", "surrogatepass"), _TOKEN.encode("ascii"))


#: Row 1078: the refusal of a state-changing request without the token (any route). The three wipe actions keep REFUSED.
#: Row 1217: one whole sentence pair that is a key in all 12 locales, so a page shows it in the reader's language
#: (app-core.js ooServerText, pinned by tests/test_server_refusals_translated_row1127.py).
MISSING = ("This request did not carry the app's action token (X-OO-Action-Token): reload the page and try again. "
           "A script reads the token from GET /api/legal/action-token.")

#: Row 1078: the answer header that tells a page its token is stale (the server restarted), so it reads the new one and sends
#: the request again; the refusal comes before any route runs, so sending it again repeats nothing.
REFUSED_HEADER = "X-OO-Action-Token-Refused"


def token_matches(request: Request) -> bool:
    """Row 1078 (R1037): the request carries the token this process handed out (constant-time compare). No Origin is needed
    here: the CSRF middleware already refuses a foreign one, and a program that is not a browser sends none."""
    given = request.headers.get(ACTION_TOKEN_HEADER, "")
    return hmac.compare_digest(given.encode("utf-8", "surrogatepass"), _TOKEN.encode("ascii"))


async def require_this_page(request: Request) -> None:
    """Async: it reads headers only, and a plain ``def`` would wait for one of the shared request threads in front of a wipe (row 1337). A route dependency, so the refusal comes before the body is even validated (403, never a 422 that reads the body)."""
    if not from_this_page(request):
        raise HTTPException(status_code=403, detail=REFUSED)
