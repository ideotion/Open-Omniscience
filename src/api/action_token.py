"""Rows 1034 (R1026, R1032): the per-start token the three wipe actions require.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Declining the legal documents, the panic wipe and the uninstall destroy the app's data and keys, and all three answer while an
encrypted store is LOCKED (R1032: a locked app can still be wiped without its passphrase, as a seized-machine owner may need).
So they need more than the Origin check every state-changing call passes, which lets a client that sends no Origin through:

* the request must CARRY an Origin, and it must name this server (``_foreign_origin``), and
* the ``X-OO-Action-Token`` header must hold this token, made fresh at each start and handed out only by
  ``GET /api/legal/action-token`` (and the documents payload the first-launch page already reads).

A page on another origin can read that answer only if CORS ``allow_origins`` lists it (by default http://localhost:8000 and
http://127.0.0.1:8000, which is this app when it runs on 8000); even then its POST is refused, because its Origin is not this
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
REFUSED = "this action is accepted only from the app's own page; reload the page and try again"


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


def require_this_page(request: Request) -> None:
    """A route dependency, so the refusal comes before the body is even validated (403, never a 422 that reads the body)."""
    if not from_this_page(request):
        raise HTTPException(status_code=403, detail=REFUSED)
