"""The request-body shapes of the state-changing operations are pinned by route (audit 0.5.0 item 35, item 3; R315).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``docs/SECURITY.md`` names three layers between a cross-site page and a state-changing request: the Host allow-set, the Origin / Referer
middleware, and FastAPI's strict JSON body check. The third applies only to a route that DECLARES a required JSON body. Measured on
2026-10-27 (``/mnt/project-files/audit-0.5.0/proposal-raw-body-content-type-2026-10-27.md``), the 317 POST / PUT / PATCH / DELETE operations of
the schema are:

* 165 declare an ``application/json`` body (the strict check applies);
* 148 declare none; THREE of them read the body themselves, so a ``text/plain`` or form POST reaches the parser and only the Origin layer
  stands before it: ``POST /api/claims/trail-bundle/verify`` (``await request.body()``, a pure check) and the two corpus-writing uploads
  ``POST /api/newsletters/import`` and ``POST /api/documents/pdf/upload`` (``await request.form()``: multipart in practice, declared as
  nothing; measured 2026-10-27 to answer 200 to NO body at all and to create the "Imported newsletters (.eml)" source row on an empty POST; since R663
  both answer 415 to anything but multipart/form-data);
* 4 declare ``multipart/form-data``, a "simple request" type a browser sends cross-site without a preflight.

A new route can add a SIXTH shape (a raw-stream reader, a ``text/plain`` model, a form body) without changing any count above and
without any other test noticing. This file fails by NAME when that happens, so whoever adds it decides, in the PR, whether the Origin
layer alone is enough for it, and records the answer in the table below.

What it pins: the multipart set by route; the raw-body readers by function (an AST scan of ``src/`` for ``.body()`` / ``.stream()`` /
``.form()`` / ``.json()`` on a name that is a request); every operation's declared shape being one of the three; and the per-shape counts
as floors on both install profiles (R283).

Stated limits: the scan sees a request read through a name that is ``request``, ``req`` or ``http_request`` (``req`` names pydantic models in
``src/`` today, so a ``req.json()`` there would be a false positive to list), or through any parameter annotated ``Request``; a handler
that reads ``self.request``, builds a ``starlette.requests.Request`` from a scope, reads ``receive`` directly, or shares a function name with
another in the same file (one key) is invisible or merged. Every state-changing route is assumed to be in the schema: a route declared with
``include_in_schema=False`` would be invisible here (today all hidden routes are GET). The stated layers are the Host allow-set and the Origin
layer; "the Origin layer alone" below means the layer that stands in front of the parser beyond the Host check. A route that declares a JSON body
but is never given one (every field optional) is a JSON-shape route here; its behaviour with no body is the Origin ratchet's business
(``tests/test_origin_guard_every_route.py``).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.test_get_routes_side_effects import _analysis_extra_installed

_METHODS = ("post", "put", "patch", "delete")
_ROOT = Path(__file__).resolve().parent.parent

# (METHOD, path) -> why this route takes a multipart body. A fifth entry is a new simple-request surface: add it only with the sentence that
# says what bounds the upload and what the Origin layer is the only guard for.
_MULTIPART: dict[tuple[str, str], str] = {
    ("POST", "/api/catalog/import"): "a source-catalogue sheet upload; the file part is required (422 without it, 400 for an empty file), bounded at _MAX_IMPORT_BYTES after the read",
    ("POST", "/api/diagnostics/source-qualification-merge"): "per-instance qualification exports; every part is optional, so an empty multipart or url-encoded POST answers 200 (it computes, it writes "
    "no file); any other Content-Type, or none, answers 415 before the handler runs (R663, test_upload_media_types.py)",
    ("POST", "/api/commodities/{symbol}/prices/import-csv"): "a price CSV, bounded read of 16 MiB; the commodity router needs the [analysis] extra",
    ("POST", "/api/verify/image-metadata"): "an image for EXIF extraction, bounded read of 50 MiB; no write",
}
# Listed because the install without the `[analysis]` extra (numpy, pandas, scipy, sklearn, statsmodels) does not mount it.
_NEEDS_ANALYSIS_EXTRA = {("POST", "/api/commodities/{symbol}/prices/import-csv")}

# "file::function" -> the route it serves and why a raw body is read there. The route is a "declares no body" operation in the schema
# (that is how a raw reader hides), which test_each_raw_reader_serves_a_route_that_declares_no_body pins.
_RAW_BODY_READERS: dict[str, tuple[tuple[str, str], str]] = {
    "src/api/conflict.py::conflict_import": (
        ("POST", "/api/conflict/import"),
        "a UCDP GED or Candidate release file the person downloaded, posted as the raw body (row 1149, offline path); any Content-Type "
        "but application/octet-stream or application/zip, or none, answers 415 before the body is read; a declared length past "
        "MAX_FILE_BYTES (128 MiB) is refused before reading and the stream stops at the chunk that crosses it (413); the bytes are "
        "checked (ZIP shape, release name, header) before anything is written, then held in memory for the one load job, which "
        "writes conflict_datasets and conflict_events with the atomic swap (tests/test_conflict_store.py)",
    ),
    "src/api/claims.py::verify_claim_trail_bundle": (
        ("POST", "/api/claims/trail-bundle/verify"),
        "a trail bundle is posted as the raw ZIP body; a pure check (no database, no write); the read itself is bounded at MAX_VERIFY_BYTES (413): "
        "a larger Content-Length is refused before reading and the stream stops at the chunk that crosses it (row 1033). Reads only application/zip or application/octet-stream: any other "
        "Content-Type, or none, answers 415 before the body is read (R315 option 1, taken 2026-11-08; pinned by "
        "test_the_trail_bundle_verify_refuses_the_simple_request_types)",
    ),
    "src/api/ingestion.py::import_newsletters": (
        ("POST", "/api/newsletters/import"),
        "local .eml files ingested anonymised into the corpus; parses request.form() itself, so the schema shows no body; any Content-Type but "
        "multipart/form-data, or none, answers 415 before the form is read or the source row is created (R663, test_upload_media_types.py); "
        "an EMPTY multipart POST still gets-or-creates the 'Imported newsletters (.eml)' source row (stated limit); per-file bound "
        "_MAX_EML_BYTES on the in-memory read, not on the upload; no route split (R663)",
    ),
    "src/api/ingestion.py::upload_pdfs": (
        ("POST", "/api/documents/pdf/upload"),
        "local PDFs ingested into the corpus; parses request.form() itself; any Content-Type but multipart/form-data, or none, answers 415 "
        "before the form is read (R663); per-file bound _MAX_PDF_BYTES (200 MiB) on the in-memory read, not on the upload",
    ),
}

# A dependency that reads again the body of a route that declares a JSON body, so it opens nothing a schema reader cannot see. Its routes
# are held by test_a_body_is_read_again_only_for_the_listed_routes_which_declare_it.
_BODY_READ_AGAIN: dict[str, tuple[frozenset[tuple[str, str]], str]] = {
    "src/api/unique_body.py::body_repeats_a_field": (
        frozenset({("POST", "/api/annotations/import"), ("POST", "/api/custody/verify"), ("POST", "/api/reports/evidence/verify")}),
        "says whether the JSON body gives a field twice (row 1489); FastAPI has read the same body for the route by then, whatever its "
        "Content-Type, and Starlette keeps the bytes, so nothing more is read from the connection; a pure check, no write",
    ),
}

# Per-shape counts on 2026-10-27 (main d165a4229), as FLOORS: new routes are welcome, fewer means the finder stopped seeing routes.
# Full install: 165 JSON, 148 none, 4 multipart = 317. Without the [analysis] extra: 156, 147, 3 = 306 (the commodity, statistical-analysis and
# article-similarity routers are disabled there; one of the missing 11 is the multipart price import). Measured with the five packages blocked.
_FLOOR_FULL = {"json": 165, "none": 148, "multipart": 4}
_FLOOR_CORE_ONLY = {"json": 156, "none": 147, "multipart": 3}
_FLOOR = _FLOOR_FULL if _analysis_extra_installed() else _FLOOR_CORE_ONLY

_REQUEST_NAMES = frozenset({"request", "req", "http_request"})
_READ_METHODS = frozenset({"body", "stream", "form", "json"})


def _shape(op: dict) -> str:
    """``json`` / ``none`` / ``multipart`` for a schema operation, else the sorted content types joined (an unknown shape)."""
    body = op.get("requestBody")
    if not body:
        return "none"
    kinds = sorted(body.get("content", {}))
    if kinds == ["application/json"]:
        return "json"
    if kinds == ["multipart/form-data"]:
        return "multipart"
    return "+".join(kinds) or "empty-body-declaration"


def _fresh_app():
    """A private app wired by the app's own ``wire``: the shared ``src.api.main.app`` is mutated by other tests (one mounts a temporary
    route on it), and an exact-set check must not read a process-global."""
    from fastapi import FastAPI

    from src.api._wiring import wire

    app = FastAPI()
    wire(app)
    return app


def _operations() -> list[tuple[str, str, str]]:
    """(METHOD, path, shape) for every state-changing operation of the app's own schema."""
    out = []
    for path, ops in _fresh_app().openapi()["paths"].items():
        for method, op in ops.items():
            if method in _METHODS:
                out.append((method.upper(), path, _shape(op)))
    return sorted(out)


def _raw_readers(root: Path) -> set[str]:
    """``file::function`` for every function under ``root`` that reads a request's body, stream or form."""
    found: set[str] = set()
    for f in sorted((root / "src").rglob("*.py")):
        if "static" in f.relative_to(root).parts:
            continue
        found |= _raw_readers_in(f.read_text(encoding="utf-8"), f.relative_to(root).as_posix())
    return found


def _raw_readers_in(source: str, name: str) -> set[str]:
    found: set[str] = set()
    tree = ast.parse(source)

    def request_params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        """Parameters annotated ``Request`` (plain or dotted), whatever they are called."""
        out = set()
        for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
            ann = a.annotation
            if (isinstance(ann, ast.Name) and ann.id == "Request") or (isinstance(ann, ast.Attribute) and ann.attr == "Request"):
                out.add(a.arg)
        return out

    def walk(node: ast.AST, enclosing: str | None, names: frozenset[str]) -> None:
        for child in ast.iter_child_nodes(node):
            inner, inner_names = enclosing, names
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner, inner_names = child.name, names | request_params(child)
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in _READ_METHODS
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id in names
            ):
                found.add(f"{name}::{enclosing or '<module>'}")
            walk(child, inner, inner_names)

    walk(tree, None, _REQUEST_NAMES)
    return found


@pytest.fixture(scope="module")
def operations():
    return _operations()


def test_every_state_changing_operation_declares_one_of_the_three_shapes(operations):
    odd = sorted((m, p, s) for m, p, s in operations if s not in ("json", "none", "multipart"))
    assert not odd, (
        "these operations declare a request body that is none of JSON, nothing or multipart/form-data (a text/plain model, a form body, "
        "a raw stream type): decide whether the Origin layer alone is enough for each, then teach this file the new shape. "
        f"{odd}"
    )


def test_the_multipart_operations_are_exactly_the_listed_ones(operations):
    got = {(m, p) for m, p, s in operations if s == "multipart"}
    want = set(_MULTIPART) if _analysis_extra_installed() else set(_MULTIPART) - _NEEDS_ANALYSIS_EXTRA
    assert got == want, (
        f"multipart operations not listed in _MULTIPART: {sorted(got - want)}; listed but not multipart or not mounted: {sorted(want - got)}"
    )


def test_the_per_shape_counts_have_not_fallen(operations):
    counts = {s: sum(1 for _m, _p, x in operations if x == s) for s in ("json", "none", "multipart")}
    low = {s: (counts[s], _FLOOR[s]) for s in _FLOOR if counts[s] < _FLOOR[s]}
    assert not low, (
        f"fewer operations of a body shape than on 2026-10-27 (found, floor): {low} -- routes were removed (lower the floor, with a reason) "
        "or the schema finder stopped seeing them"
    )


def test_the_raw_body_readers_are_exactly_the_listed_ones():
    got = _raw_readers(_ROOT)
    listed = set(_RAW_BODY_READERS) | set(_BODY_READ_AGAIN)
    assert got == listed, (
        f"functions reading a request's raw body that are not listed in _RAW_BODY_READERS: {sorted(got - listed)}; "
        f"listed but no longer reading one: {sorted(listed - got)}. A raw reader sits behind the Origin layer alone: say in "
        "the table what bounds it and whether it writes."
    )


def test_each_raw_reader_serves_a_route_that_declares_no_body(operations):
    shapes = {(m, p): s for m, p, s in operations}
    for func, (route, reason) in _RAW_BODY_READERS.items():
        assert reason.strip(), func
        assert shapes.get(route) == "none", (
            f"{func} is listed as serving {route}, which the schema shows with shape {shapes.get(route)!r}; a raw reader hides in the "
            "'declares no body' group, so a change here means the route or the table moved"
        )


def _users_of_the_second_read(source: str) -> set[str]:
    """The functions of ``source`` that take ``body_repeats_a_field`` as a parameter or in a decorator, under either name.
    Not seen: another name for it (``import ... as``), a plain call of it, and a router's own ``dependencies=``; src has none of these."""
    names = {"BodyRepeatsAField", "body_repeats_a_field"}
    if not any(n in source for n in names):
        return set()
    return {
        f.name
        for f in ast.walk(ast.parse(source))
        if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)
        for part in (f.args, *f.decorator_list)
        for n in ast.walk(part)
        if (isinstance(n, ast.Name) and n.id in names) or (isinstance(n, ast.Attribute) and n.attr in names)
    }


def test_the_second_read_is_found_in_a_parameter_or_a_decorator():
    assert _users_of_the_second_read(
        "def a(b: X, r: BodyRepeatsAField = False): ...\n"
        "async def b(q: int = Query(5), db: S = Depends(get_db), r: BodyRepeatsAField = False): ...\n"
        "def c(r: bool = Depends(body_repeats_a_field)): ...\n"
        "def d(r: unique_body.BodyRepeatsAField = False): ...\n"
        "@router.post('/x', dependencies=[Depends(body_repeats_a_field)])\ndef e(): ...\n"
        "def not_one(x: int):  # BodyRepeatsAField\n    ...\n"
    ) == {"a", "b", "c", "d", "e"}


def test_a_body_is_read_again_only_for_the_listed_routes_which_declare_it(operations):
    shapes = {(m, p): s for m, p, s in operations}
    ids = {op.get("operationId", ""): (method.upper(), path)
           for path, ops in _fresh_app().openapi()["paths"].items() for method, op in ops.items() if method in _METHODS}
    users = set().union(*(_users_of_the_second_read(f.read_text(encoding="utf-8")) for f in sorted((_ROOT / "src").rglob("*.py"))))
    of_each = {name: {route for op_id, route in ids.items() if op_id.startswith(name + "_api_")} for name in users}
    assert all(of_each.values()), of_each  # a user that is no route of the schema is not looked past
    [(routes, reason)] = _BODY_READ_AGAIN.values()
    assert reason.strip() and set().union(*of_each.values()) == routes
    assert {shapes.get(route) for route in routes} == {"json"}


def test_each_raw_reader_is_the_endpoint_of_its_listed_route():
    """The table's function -> route pairs are checked against the schema's operation ids (FastAPI builds one from the endpoint's function
    name and the path), so swapping two rows cannot pass."""
    ids = {
        (method.upper(), path): op.get("operationId", "")
        for path, ops in _fresh_app().openapi()["paths"].items()
        for method, op in ops.items()
        if method in _METHODS
    }
    for func, (route, _reason) in _RAW_BODY_READERS.items():
        name = func.split("::")[1]
        assert ids.get(route, "").startswith(name + "_"), f"{func} is not the endpoint of {route}: operation id {ids.get(route)!r}"


def test_the_scanner_finds_a_raw_reader_and_only_a_raw_reader():
    """Liveness, so a green scan is not a blind one: the readers it must see, and the uses it must not."""
    seen = _raw_readers_in(
        "async def handler(request):\n    data = await request.body()\n"
        "async def streaming(req):\n    async for chunk in req.stream():\n        pass\n"
        "async def forms(request):\n    return await request.form()\n"
        "async def js(request):\n    return await request.json()\n"
        "async def renamed(r: Request):\n    return await r.body()\n"
        "async def dotted(incoming: starlette.requests.Request):\n    return await incoming.form()\n",
        "x.py",
    )
    assert seen == {"x.py::handler", "x.py::streaming", "x.py::forms", "x.py::js", "x.py::renamed", "x.py::dotted"}, seen
    quiet = _raw_readers_in(
        "def a(request):\n    return request.url.path\n"
        "def b(response):\n    return response.json()\n"  # an HTTP client's reply, not a request
        "def c(request):\n    return request.headers.get('x')\n",
        "y.py",
    )
    assert quiet == set(), quiet


def test_the_real_scan_runs_over_real_files():
    """An empty glob must not pass: the real scan finds the known readers."""
    assert "src/api/claims.py::verify_claim_trail_bundle" in _raw_readers(_ROOT)


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"])
def test_the_trail_bundle_verify_refuses_the_simple_request_types(content_type):
    """R315 option 1 (OPEN_QUEUE item 14): the raw-ZIP reader answers 415 to the three types a browser sends cross-site without a
    preflight, so none of them reaches the parser even if the Origin layer were bypassed. Measured 2026-10-27, all three answered 200
    ``not_zip``. The route is a pure check that needs no database, so a private app answers it."""
    from fastapi.testclient import TestClient

    with TestClient(_fresh_app()) as c:
        r = c.post("/api/claims/trail-bundle/verify", content=b"x=1", headers={"content-type": content_type})
    assert r.status_code == 415, (content_type, r.status_code, r.text)
