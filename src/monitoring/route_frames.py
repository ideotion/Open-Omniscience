"""Which API route a request thread is serving, by its route TEMPLATE only (row 1119).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A memory snapshot lists every thread by name and frames (``session_hwm.thread_snapshot``); a request thread is an
``AnyIO worker thread`` whose innermost frame is usually inside SQLAlchemy or the driver, so a request holding a large
result could not be tied to its route (row 1118 closed as not found for that reason). This module maps the code object of
each route's endpoint function to the route's template, such as ``GET /api/articles/{article_id}``, and finds it by
walking a thread's frames outward.

WHAT IT NEVER RECORDS, because the diagnostics bundle is shared by the user: path parameter values, the query string, a
body, a search term or an article id. Nothing of a request is read at all: the template is the route's own static text,
found from the code that is running, never from the request object.
"""

from __future__ import annotations

import inspect
import threading
import types
from typing import Any

#: How many frames outward from the innermost one are looked at. The endpoint sits a few frames above SQLAlchemy and the
#: driver; past this a thread is not taken to be serving a route.
_WALK_MAX = 120

_LOCK = threading.Lock()
_APP: Any = None
_TEMPLATES: dict[types.CodeType, str] = {}
_BUILT_FOR = -1


def set_app(app: Any) -> None:
    """The app whose routes are looked up (``src.api.main`` calls this once). The map is built on first use, when every
    route exists."""
    global _APP, _BUILT_FOR
    with _LOCK:
        _APP = app
        _BUILT_FOR = -1


def _template(route: Any) -> str | None:
    path = getattr(route, "path", None)
    if not isinstance(path, str):
        return None
    methods = getattr(route, "methods", None) or ()
    verbs = ",".join(sorted(m for m in methods if isinstance(m, str) and m != "HEAD"))
    return f"{verbs} {path}" if verbs else path


def _codes_of(fn: Any) -> list[types.CodeType]:
    out: list[types.CodeType] = []
    seen: set[int] = set()
    f = fn
    for _ in range(8):  # the endpoint, then what its decorators wrap
        code = getattr(f, "__code__", None)
        if isinstance(code, types.CodeType) and id(code) not in seen:
            seen.add(id(code))
            out.append(code)
        nxt = getattr(f, "__wrapped__", None)
        if nxt is None:
            break
        f = nxt
    return out


def _templates() -> dict[types.CodeType, str]:
    global _TEMPLATES, _BUILT_FOR
    with _LOCK:
        app = _APP
        if app is None:
            return {}
        routes = list(getattr(app, "routes", ()) or ())
        if _BUILT_FOR == len(routes):
            return _TEMPLATES
        built: dict[types.CodeType, str] = {}
        for route in routes:
            endpoint = getattr(route, "endpoint", None)
            text = _template(route)
            if endpoint is None or text is None or not inspect.isfunction(inspect.unwrap(endpoint)):
                continue
            for code in _codes_of(endpoint):
                built.setdefault(code, text)  # one function serving two routes keeps the first: deterministic
        _TEMPLATES, _BUILT_FOR = built, len(routes)
        return built


def route_of(frame: types.FrameType | None) -> str | None:
    """The template of the route whose endpoint is running in the thread at ``frame`` (its innermost frame), or None.
    Reads code objects only; never a local variable, an argument or the request. Never raises."""
    try:
        templates = _templates()
        if not templates:
            return None
        f = frame
        for _ in range(_WALK_MAX):
            if f is None:
                return None
            hit = templates.get(f.f_code)
            if hit is not None:
                return hit
            f = f.f_back
        return None
    except Exception:  # noqa: BLE001 - instrumentation is never a failure
        return None
