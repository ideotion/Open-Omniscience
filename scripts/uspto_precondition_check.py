#!/usr/bin/env python3
"""The patents PRECONDITION, as one command for the maintainer's networked machine (0.7 gate row A; S07-01 S0; row 1001).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. The 0.7 patents vertical rests on one unverified fact (V1 pathway §4.1, amendment 3): is a USPTO bulk file -- the Patent
Assignment daily XML (PADX) first -- downloadable WITHOUT a key, or is it behind the Open Data Portal's API key and its ID.me
sign-up? Under V1-2 a key-gated source is out "at all", so a gated answer is a DECLINE of the patents half, recorded with its
facts, never a slip and never a workaround (a key the user supplies is still a key). The CPC classification may be bundled only
after its terms page was fetched and READ. A session sandbox cannot ask these hosts (they answered 000 through its proxy on
2026-09-07), so this script exists for the operator. NOTHING PATENTS-SHAPED IS BUILT BEFORE ITS ANSWER: this script parses no
patent, keeps no file and writes nothing the app reads.

WHAT IT ASKS, a fixed list (``PROBES``): no part of any address comes from the command line.

1. the Open Data Portal's dataset page for the daily assignment files (``data.uspto.gov``);
2. the Open Data Portal's product API for the same dataset, with NO key (``api.uspto.gov``): a 401 or 403 there, or a body
   that asks for an API key, is the gate showing itself; a 200 that lists files names the file to try;
3. the legacy bulk directory (``bulkdata.uspto.gov``) and its newest daily ``ad*.zip``, if it still answers;
4. one daily file, if 2 or 3 named one, read for its FIRST bytes only (``Range``), to see whether a file -- not a sign-in page --
   comes back;
5. the CPC site's home page and at most ``MAX_TERMS_PAGES`` same-site pages whose link names terms, licence, copyright, legal or
   disclaimer: their status, size, SHA-256 and the sentences that name those words, for a PERSON to read. The script never
   decides that a licence permits bundling; the ✅ is a human's.

Redirects are followed one hop at a time and only between the hosts above (``ALLOWED_HOSTS``). A hop that leaves them is NOT
followed: the report names the host it pointed at (a sign-in service there is the answer this check looks for). Each body is read
under ``MAX_BODY_BYTES``; no cookie, header value or page text beyond the matched sentences is kept.

THE CONSENT. It asks the network only with ``--online``, the operator's consent for this run; without it, it prints the hosts it
would ask and exits 2 having sent nothing. Requests go through the app's guarded session (``src.safety.fetcher.guarded_session``):
the app's protected mode and proxy are honoured, and ``unknown`` or ``refused`` transport stops the run before anything is sent,
as in ``scripts/stat_news_check.py``. The app's airplane switch lives in the app's process and cannot be seen from here, so the
flag is the consent.

THE ARTIFACT (``--out``, JSON, at most ``MAX_REPORT_BYTES`` so it can be sent back; ``--out-md`` the paragraph for
``docs/product/RELEASE_0.7_GATE.md`` §3): every request with its status, content type, declared length, the kind of the first bytes
(``zip``, ``gzip``, ``xml``, ``html``, ``json``, ``other``, ``empty``) and whether the body asks for a key or a sign-in; then the
verdicts. ``padx``: ``keyless`` (a daily file's first bytes came back with no key sent), ``gated`` (every route answered 401/403,
asked for a key, or sent the request to a sign-in host) or ``inconclusive`` (anything else: the report says what to look at).
``cpc_terms``: ``fetched, a person reads it`` or ``not fetched``. Exit 0 when the artifact is written, 2 refused, 1 the run failed.

    python scripts/uspto_precondition_check.py                 # lists the hosts, sends nothing
    python scripts/uspto_precondition_check.py --online --out uspto-precondition.json --out-md uspto-precondition.md
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

#: The only hosts a request or a followed redirect may reach.
ALLOWED_HOSTS: tuple[str, ...] = (
    "data.uspto.gov",
    "api.uspto.gov",
    "bulkdata.uspto.gov",
    "www.cooperativepatentclassification.org",
    "cooperativepatentclassification.org",
)
#: The fixed first requests, by name. Gathered 2026-12-10 from USPTO's data.gov record for "Patent Assignment XML (1980-present)"
#: (daily files: the ``pasdl`` dataset; annual backfile ``pasyr``) and the legacy bulk path; unconfirmed until this script runs.
PROBES: dict[str, str] = {
    "odp_dataset_page": "https://data.uspto.gov/bulkdata/datasets/pasdl",
    "odp_product_api": "https://api.uspto.gov/api/v1/datasets/products/pasdl",
    "legacy_directory": "https://bulkdata.uspto.gov/data/patent/assignment/",
    "cpc_home": "https://www.cooperativepatentclassification.org/",
}
MAX_BODY_BYTES = 2_000_000
#: The first bytes of a daily file: enough to tell a ZIP or XML from a sign-in page.
FILE_HEAD_BYTES = 65_536
MAX_TERMS_PAGES = 3
MAX_REDIRECTS = 5
MAX_EXCERPTS = 12
MAX_EXCERPT_CHARS = 400
MAX_REPORT_BYTES = 200_000

_TERMS_WORDS = ("terms", "licen", "copyright", "legal", "disclaimer", "conditions of use", "reuse", "open data", "cc0", "public domain")
#: Words LISTED for the person reading the report (``key_words_seen``); never a verdict on their own.
_KEY_WORDS = ("api key", "api_key", "apikey", "x-api-key", "id.me", "sign in", "sign-in", "log in", "login", "register", "unauthorized")
#: Words that make an API's ERROR answer a gate: only the key and sign-up words, never "register" or "login", which a product
#: description may well hold (a false "gated" declines the patents half, the costliest wrong verdict here).
_GATE_WORDS = ("api key", "api_key", "apikey", "x-api-key", "id.me", "unauthorized")
#: What of a page the link scan reads: a page past this is cut, so a pathological one cannot stall the run.
MAX_SCAN_BYTES = 300_000
MAX_URL_CHARS = 300
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")
_DAILY_NAME = re.compile(r"/ad[0-9]{8}\.(?:zip|xml)$", re.I)
_DAILY_ZIP = re.compile(r'href="([^"]*?\bad[0-9]{8}\.zip)"', re.I)
# Every repeat is bounded and no attribute run crosses a "<", so a scan stays linear on any page (delta security reads of
# #2670 measured 14-35 s per page on the unbounded forms). The link text may hold inner tags (<span>Terms</span>).
_HREF = re.compile(r'<a\b[^<>]{0,2000}?\bhref="([^"<>]{1,2000})"[^<>]{0,2000}>((?:[^<]|<(?!/a\s*>)){0,500})', re.I)
_TAG = re.compile(r"<[^<>]{0,2000}>")
_SPACE = re.compile(r"\s+")


def _host_of(url: str) -> str | None:
    """The lower-case host of an address, or None when it is not a plain DNS name (never echo what a server wrote otherwise)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return None
    return host if _HOST.fullmatch(host) else None


def _allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    return parsed.scheme == "https" and _host_of(url) in ALLOWED_HOSTS and port in (None, 443)


def _join(base: str, href: str) -> str | None:
    """``urljoin`` that answers None for an address it cannot read (a malformed one costs that link, never the run)."""
    try:
        return urljoin(base, href)
    except ValueError:
        return None


def _printable(text: str, limit: int) -> str:
    """Printable characters only (no control or bidi character reaches the report a person reads), cut to ``limit``."""
    return "".join(ch for ch in text if ch.isprintable())[:limit]


def _shown(url: str) -> str:
    """An address as the report keeps it: scheme, host and path, no query or fragment (a signed token stays out), printable, cut."""
    try:
        p = urlparse(url)
        return _printable(f"{p.scheme}://{p.hostname or ''}{p.path}", MAX_URL_CHARS)
    except ValueError:
        return "(an address that could not be read)"


def _gate_in_json(text: str) -> bool:
    """Whether a JSON answer is an ERROR that names a key or a sign-up: an object with an error or message field holding a gate word."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):  # a deeply nested body raises RecursionError, not ValueError
        return False
    if not isinstance(data, dict):
        return False
    said = " ".join(str(data.get(k, "")) for k in ("error", "message", "fault", "errorDetails", "detail")).lower()
    return any(w in said for w in _GATE_WORDS)


def first_bytes_kind(head: bytes) -> str:
    """What the first bytes of a body are, by their magic, never by the server's word for it."""
    h = head.lstrip()[:64]
    if not head:
        return "empty"
    if head[:4] == b"PK\x03\x04":
        return "zip"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    low = h.lower()
    if low.startswith(b"<?xml") or low.startswith(b"<!doctype us-patent") or low.startswith(b"<us-patent"):
        return "xml"
    if low.startswith(b"<!doctype html") or low.startswith(b"<html"):
        return "html"
    if low[:1] in (b"{", b"["):
        return "json"
    return "other"


def _get(session: Any, url: str, *, head_only: bool = False) -> tuple[dict, bytes]:
    """One request, redirects followed by hand between ``ALLOWED_HOSTS`` only. Returns its record and the bytes read."""
    rec: dict[str, Any] = {"url": _shown(url), "hops": [], "status": None, "content_type": None, "declared_length": None,
                           "bytes_read": 0, "first_bytes": None, "asks_for_key": False, "left_for_host": None, "error": None}
    headers = {"Range": f"bytes=0-{FILE_HEAD_BYTES - 1}"} if head_only else {}
    cap = FILE_HEAD_BYTES if head_only else MAX_BODY_BYTES
    session.get_redirect_target = lambda _resp: None  # redirects are read here, hop by hop (src.stats.fetch._bounded_get's reason)
    target = url
    body = b""
    try:
        for _hop in range(MAX_REDIRECTS + 1):
            resp = session.get(target, headers=headers, timeout=30, stream=True, allow_redirects=False)
            status = int(resp.status_code)
            if 300 <= status < 400 and resp.headers.get("Location"):
                nxt = _join(target, str(resp.headers.get("Location")))
                resp.close()
                rec["hops"].append({"status": status, "to_host": _host_of(nxt) if nxt else None})
                if nxt is None or not _allowed(nxt):
                    rec["status"] = status
                    other = _host_of(nxt) if nxt else None
                    if other is not None and other not in ALLOWED_HOSTS:
                        rec["left_for_host"] = other  # a real move to another host: the fact a "gated" verdict may rest on
                    else:
                        # An http downgrade, another port or an unreadable address is not a gate: it reads inconclusive.
                        rec["error"] = "redirect refused (scheme, port or unreadable address)"
                    return rec, b""
                target = nxt
                continue
            rec["status"] = status
            rec["content_type"] = _printable(str(resp.headers.get("Content-Type") or ""), 100) or None
            declared = str(resp.headers.get("Content-Length") or "").strip()
            rec["declared_length"] = int(declared) if declared.isascii() and declared.isdigit() else None
            chunks: list[bytes] = []
            n = 0
            cut = False
            stream = iter(resp.iter_content(16_384))
            for chunk in stream:
                chunks.append(chunk)
                n += len(chunk)
                if n >= cap:
                    cut = n > cap or next(stream, b"") != b""  # a body exactly at the cap that ended is not cut
                    break
            resp.close()
            body = b"".join(chunks)[:cap]
            rec["bytes_read"] = len(body)
            # The body was cut at the cap: any hash of it is of the part read, and the report says so beside it.
            rec["truncated"] = cut
            rec["first_bytes"] = first_bytes_kind(body)
            text = body[:200_000].decode("utf-8", "replace") if rec["first_bytes"] in ("html", "json", "other", "empty") else ""
            # A 401/403, or an API answer that names a key, is the gate. A web page's "Sign in" link is a word on a page: it is
            # listed for the person reading the report, never counted as a gate.
            rec["asks_for_key"] = status in (401, 403) or (rec["first_bytes"] == "json" and status >= 400 and _gate_in_json(text))
            rec["key_words_seen"] = sorted({w for w in _KEY_WORDS if w in text.lower()})
            return rec, body
        rec["error"] = "too many redirects"
    except Exception as exc:  # noqa: BLE001 - every failure is a recorded fact of the run, by its class only
        rec["error"] = type(exc).__name__
    return rec, b""


def _file_from_api(body: bytes) -> str | None:
    """The first daily-file address an API answer names, on an allowed host. The answer's shape is not known before it is read."""
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except (ValueError, RecursionError):  # a deeply nested body raises RecursionError, not ValueError
        return None
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and "download" in k.lower() and v.startswith("https://"):
                    found.append(v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    # A DAILY file only (``ad`` + a date), as the listing's pattern: an annual backfile must not be called a daily file.
    ok = [u for u in found if _allowed(u) and _daily_path(u)]
    return sorted(ok)[-1] if ok else None


def _daily_path(url: str) -> bool:
    """Whether the PATH that would be requested names a daily file. A ";" or a fragment is refused: either can make a name
    look daily while another path is what gets fetched (delta security read of #2670)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if ";" in url or "#" in url:
        return False
    return bool(_DAILY_NAME.search(parsed.path))


def _file_from_listing(base: str, body: bytes) -> str | None:
    names = [_join(base, n) for n in _DAILY_ZIP.findall(body[:MAX_SCAN_BYTES * 10].decode("utf-8", "replace"))]
    ok = sorted(u for u in names if u is not None and _allowed(u))
    return ok[-1] if ok else None


def _text(html: bytes) -> str:
    return _SPACE.sub(" ", _TAG.sub(" ", html.decode("utf-8", "replace"))).strip()


def terms_links(base: str, html: bytes) -> list[str]:
    """Same-site links whose address or text names terms, licence, copyright, legal or disclaimer, in page order."""
    out: list[str] = []
    for href, label in _HREF.findall(html[:MAX_SCAN_BYTES].decode("utf-8", "replace")):
        joined = _join(base, href.strip())
        if joined is None:
            continue
        url = joined.split("#", 1)[0]
        hay = (href + " " + _TAG.sub(" ", label)).lower()
        if _allowed(url) and _host_of(url) == _host_of(base) and any(w in hay for w in _TERMS_WORDS) and url not in out:
            out.append(url)
    return out[:MAX_TERMS_PAGES]


def excerpts(html: bytes) -> list[str]:
    """The sentences of a page that name a terms word, each cut short: for a person to read, never judged here."""
    out: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", _text(html[:MAX_SCAN_BYTES])):
        if any(w in sentence.lower() for w in _TERMS_WORDS):
            out.append(_printable(sentence, MAX_EXCERPT_CHARS))
            if len(out) >= MAX_EXCERPTS:
                break
    return out


def padx_verdict(records: dict[str, dict]) -> tuple[str, str]:
    """``keyless`` / ``gated`` / ``inconclusive``, with the sentence that says why. A verdict is read from facts, never assumed."""
    f = records.get("daily_file")
    if f and f.get("status") in (200, 206) and f.get("first_bytes") in ("zip", "gzip", "xml") and not f.get("left_for_host"):
        return "keyless", "A daily assignment file's first bytes came back without any key or sign-in being sent."
    api = records.get("odp_product_api") or {}
    legacy = records.get("legacy_directory") or {}
    api_gated = bool(api.get("asks_for_key") or api.get("left_for_host"))
    file_gated = bool(f and (f.get("status") in (401, 403) or f.get("asks_for_key") or f.get("left_for_host")))
    legacy_gone = legacy.get("status") in (401, 403, 404, 410) or bool(legacy.get("left_for_host"))
    if (api_gated and legacy_gone and not f) or file_gated:
        return "gated", ("The file listing asked for a key or a sign-in (or sent the request to another host) and no other route "
                         "named a file" if not file_gated else "The daily file itself asked for a key or a sign-in, or was sent "
                         "to another host") + ": no file came back without a key."
    return "inconclusive", "No daily file came back and the routes did not show a gate either: read the records before deciding."


def run(session: Any, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> dict:
    records: dict[str, dict] = {}
    bodies: dict[str, bytes] = {}
    for name, url in PROBES.items():
        records[name], bodies[name] = _get(session, url)
    file_url = None
    api = records["odp_product_api"]
    if api.get("status") == 200 and api.get("first_bytes") == "json":
        file_url = _file_from_api(bodies["odp_product_api"])
    if file_url is None and records["legacy_directory"].get("status") == 200:
        file_url = _file_from_listing(PROBES["legacy_directory"], bodies["legacy_directory"])
    if file_url is not None:
        records["daily_file"], _ = _get(session, file_url, head_only=True)
    terms: list[dict] = []
    if records["cpc_home"].get("status") == 200:
        for url in terms_links(PROBES["cpc_home"], bodies["cpc_home"]):
            rec, body = _get(session, url)
            rec["sha256"] = hashlib.sha256(body).hexdigest() if body else None
            rec["excerpts"] = excerpts(body) if body else []
            terms.append(rec)
    records["cpc_home"]["excerpts"] = excerpts(bodies["cpc_home"]) if bodies["cpc_home"] else []
    verdict, why = padx_verdict(records)
    fetched = [t for t in terms if t.get("status") == 200] or ([records["cpc_home"]] if records["cpc_home"].get("status") == 200 else [])
    return {
        "check": "USPTO patents precondition (0.7 gate row A; V1 pathway §4.1; row 1001)",
        "asked_at": now().isoformat(timespec="seconds"),
        "records": records,
        "cpc_terms_pages": terms,
        "verdicts": {
            "padx": verdict,
            "padx_why": why,
            "cpc_terms": "fetched, a person reads it" if fetched else "not fetched",
        },
        "rule": "V1-2: a key-gated source is out, at all; a 'gated' verdict is recorded as the patents half DECLINED, never worked around.",
        "excerpts_are": "untrusted page text, cut and filtered to printable characters; a hash of a page marked truncated is of the part read",
    }


def gate_paragraph(report: dict, transport: str) -> str:
    v = report["verdicts"]
    lines = [
        f"| {report['asked_at'][:10]} | **Patents precondition checked (row 1001, `scripts/uspto_precondition_check.py`, transport {transport}).** "
        f"PADX: **{v['padx']}** -- {v['padx_why']} CPC terms: {v['cpc_terms']}. "
        + ("Patents half: may proceed to S2 once a person has read the CPC terms. "
           if v["padx"] == "keyless" else
           "Patents half: DECLINED on its precondition under V1-2 (no key-gated source), the measurement attached. "
           if v["padx"] == "gated" else
           "Patents half: still BLOCKED; the records say what to look at. ")
        + "Artifact: the JSON report of this run. | the maintainer's networked run |",
    ]
    return "\n".join(lines) + "\n"


def fit(report: dict) -> str:
    """The report as JSON under ``MAX_REPORT_BYTES``: excerpts are dropped first, and the report says how many."""
    text = json.dumps(report, ensure_ascii=False, indent=1) + "\n"
    dropped = 0
    pages = [report["records"]["cpc_home"], *report["cpc_terms_pages"]]
    while len(text.encode("utf-8")) > MAX_REPORT_BYTES and any(p.get("excerpts") for p in pages):
        for p in pages:
            if p.get("excerpts"):
                p["excerpts"].pop()
                dropped += 1
        report["excerpts_dropped_to_fit"] = dropped
        text = json.dumps(report, ensure_ascii=False, indent=1) + "\n"
    return text


def _transport() -> str:
    from src.safety.fetcher import transport_summary
    from src.safety.settings import load_settings

    try:
        return str(transport_summary(load_settings()).get("kind", "unknown"))
    except Exception:  # noqa: BLE001 - an unreadable settings store is "unknown", which refuses below
        return "unknown"


def _session() -> Any:
    from src.ingest import DEFAULT_USER_AGENT
    from src.safety.fetcher import guarded_session

    return guarded_session(user_agent=DEFAULT_USER_AGENT, allowed_hosts=ALLOWED_HOSTS)


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--online", action="store_true", help="your consent for this run to ask the USPTO and CPC hosts")
    ap.add_argument("--out", type=Path, default=Path("uspto-precondition.json"), help="the JSON artifact to write")
    ap.add_argument("--out-md", type=Path, default=None, help="also write the RELEASE_0.7_GATE.md §3 row here")
    args = ap.parse_args(list(argv) if argv is not None else None)

    print("this run asks these hosts (and nothing else; redirects elsewhere are named, not followed):")
    for h in ALLOWED_HOSTS:
        print(f"  {h}")
    transport = _transport()
    print(f"transport: {transport} (from the app's safety settings in this data folder)")
    if transport in ("refused", "unknown"):
        print(f"refused: the transport is {transport}, so nothing would leave as your settings say. Nothing was sent.", file=sys.stderr)
        return 2
    if not args.online:
        print("refused: add --online to consent to these requests. Nothing was sent.", file=sys.stderr)
        return 2
    try:
        session = _session()
    except Exception as exc:  # noqa: BLE001 - protected mode with no proxy, an unreadable settings file
        print(f"refused before any request: the session could not be built ({type(exc).__name__})", file=sys.stderr)
        return 2
    try:
        report = run(session)
    except Exception as exc:  # noqa: BLE001 - named by class; nothing half-written
        print(f"the run failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    report["transport"] = transport
    args.out.write_text(fit(report), encoding="utf-8")
    print(f"wrote {args.out} ({args.out.stat().st_size} bytes): PADX {report['verdicts']['padx']}; CPC terms {report['verdicts']['cpc_terms']}")
    if args.out_md is not None:
        args.out_md.write_text(gate_paragraph(report, transport), encoding="utf-8")
        print(f"wrote {args.out_md}: paste it into docs/product/RELEASE_0.7_GATE.md §3")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
