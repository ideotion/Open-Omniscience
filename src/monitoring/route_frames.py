"""Which API route a request thread is serving, by its route TEMPLATE only (row 1119).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A memory snapshot lists every thread by name and frames (``session_hwm.thread_snapshot``); a request thread is an
``AnyIO worker thread`` whose innermost frame is usually inside SQLAlchemy or the driver, so a request holding a large
result could not be tied to its route (row 1118 closed as not found for that reason). This module maps the code object of
each route's endpoint function to the route's template, such as ``GET /api/articles/{article_id}/view``, and finds it
by walking a thread's frames outward. Routes inside included routers are flattened with their include prefix (FastAPI
keeps an included router as one lazy entry in ``app.routes``). Only the endpoint's OWN code is mapped, never a
decorator's wrapper, which many routes share; a function that serves two routes is left out; when one endpoint calls
another's function the outermost (the dispatched one) names the thread. A thread that is only in a wrapper, a
dependency or a shared function carries no route rather than a wrong one. LIMIT: a worker thread that is not serving a
request but calls an endpoint function directly (the diagnostics export runs the performance report) is named with that
endpoint's route.

WHAT IT NEVER RECORDS, because the diagnostics bundle is shared by the user: path parameter values, the query string, a
body, a search term or an article id. Nothing of a request is read at all: the template is the route's own static text,
found from the code that is running, never from the request object.
"""

from __future__ import annotations

import inspect
import threading
import types
from typing import Any

#: How many frames are looked at, from the innermost one outward. The whole stack of a request thread is far shorter; the
#: bound only stops a runaway walk.
_WALK_MAX = 2000

_LOCK = threading.Lock()
_APP: Any = None
_TEMPLATES: dict[types.CodeType, str] = {}
_BUILT_FOR = -1


def set_app(app: Any) -> None:
    """The app whose routes are looked up (``src.api.main`` calls this once, after every router is included)."""
    global _APP, _BUILT_FOR
    with _LOCK:
        _APP = app
        _BUILT_FOR = -1
    templates()  # built now, at startup, rather than at the first snapshot (often one taken when memory is short)


def _template(route: Any, prefix: str = "") -> str | None:
    path = getattr(route, "path", None)
    if not isinstance(path, str):
        return None
    path = prefix + path
    methods = getattr(route, "methods", None) or ()
    verbs = ",".join(sorted(m for m in methods if isinstance(m, str) and m != "HEAD"))
    return f"{verbs} {path}" if verbs else path


def _flat_routes(routes: Any, prefix: str = "", depth: int = 0) -> Any:
    """Every route with the prefix it is served under: an included router (``_IncludedRouter`` in FastAPI 0.138, a
    private class, so read by duck typing) is opened up with its include prefix."""
    for route in routes or ():
        inner = getattr(route, "original_router", None)
        if inner is not None and depth < 8:
            ctx = getattr(route, "include_context", None)
            yield from _flat_routes(getattr(inner, "routes", ()), prefix + (getattr(ctx, "prefix", "") or ""), depth + 1)
        else:
            yield route, prefix


def _templates() -> dict[types.CodeType, str]:
    """The map from each endpoint's own code object to its route template, rebuilt when the number of served routes
    changes."""
    global _TEMPLATES, _BUILT_FOR
    with _LOCK:
        app = _APP
        if app is None:
            return {}
        flat = list(_flat_routes(getattr(app, "routes", ())))
        if len(flat) == _BUILT_FOR:
            return _TEMPLATES
        built: dict[types.CodeType, str] = {}
        shared: set[types.CodeType] = set()
        for route, prefix in flat:
            endpoint = getattr(route, "endpoint", None)
            text = _template(route, prefix)
            if endpoint is None or text is None:
                continue
            try:
                own = inspect.unwrap(endpoint)
            except ValueError:  # a __wrapped__ cycle: this route is left out, not the whole map
                continue
            code = getattr(own, "__code__", None)
            if not isinstance(code, types.CodeType):
                continue
            if code in built and built[code] != text:
                shared.add(code)  # one function behind two routes: no route is named rather than the wrong one
            built.setdefault(code, text)
        for code in shared:
            del built[code]
        _TEMPLATES, _BUILT_FOR = built, len(flat)
        return built


def templates() -> dict[types.CodeType, str]:
    """The current map, for a caller that looks up many threads at once (read it once, before the thread loop). Never
    raises."""
    try:
        return _templates()
    except Exception:  # noqa: BLE001 - instrumentation is never a failure
        return {}


def route_of(frame: types.FrameType | None, known: dict[types.CodeType, str] | None = None) -> str | None:
    """The template of the route whose endpoint is running in the thread at ``frame`` (its innermost frame), or None.
    ``known`` is :func:`templates` read once by the caller. Reads code objects only; never a local variable, an argument
    or the request. Never raises."""
    try:
        templates = _templates() if known is None else known
        if not templates:
            return None
        # The OUTERMOST endpoint frame is the route that was dispatched: an endpoint may call another endpoint's function
        # (``/investigate`` returns ``read_root()``), and the inner one is not the route being served.
        found = None
        f = frame
        for _ in range(_WALK_MAX):
            if f is None:
                break
            hit = templates.get(f.f_code)
            if hit is not None:
                found = hit
            f = f.f_back
        return found
    except Exception:  # noqa: BLE001 - instrumentation is never a failure
        return None
