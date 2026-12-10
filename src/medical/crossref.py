"""The retraction join: Crossref's record of retractions and notices (Retraction Watch's included) for the papers medical.db keeps.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY (S07-01 S1, §4.2's constraint): retraction status is first-class wherever a paper is shown. PubMed's own record states a
retraction only once NLM revised it, and the update files carry only recent revisions (R750), so a paper retracted years ago
can read as a plain journal record here. Crossref publishes the publishers' own retraction and correction notices and, since
2023, the Retraction Watch database, as ``updated-by`` entries on the retracted work's record. This module asks for that, for
the papers ALREADY KEPT in medical.db, on a consented click (R1004).

WHAT LEAVES THE COMPUTER (R1004). One request per DOI, ``GET https://api.crossref.org/v1/works/<doi>``, for the DOIs of the
papers medical.db keeps and nothing else: no PMID, no title, no corpus text, no key (the API needs none), no ``mailto`` and no
contact detail of any kind -- the User-Agent is a generic client name (``USER_AGENT``). The DOIs DO leave: they are the list of
papers this install's corpus cites, and the consent text says so before the click. The session is held to ``api.crossref.org``
and ``/v1/works/`` (a redirect anywhere else is refused before it is sent), protected mode's proxy is honoured, and airplane mode
refuses before the first request with the kill switch named, and ends a run under way between two requests, named.

WHAT IS STORED (``medical_retraction_checks``, one row per DOI, replaced by each newer ANSWER -- a failure, or a "not found"
after an earlier answer, only stamps the attempt and keeps that answer): when it was asked, the outcome, and the notices
Crossref listed (type, source, date, Retraction Watch record id, the notice's DOI). Outcomes:

* ``retracted`` -- Crossref lists a retraction, withdrawal or removal for this DOI;
* ``notice`` -- Crossref lists a notice that is not one of those (a correction, an expression of concern, ...);
* ``none_listed`` -- Crossref answered and lists no notice. That is what Crossref holds on that date, NOT proof the paper stands;
* ``not_in_crossref`` -- Crossref does not know this DOI (another agency registered it, or it is mistyped);
* ``failed`` -- the request failed; the paper reads "not checked", never "not retracted".

A paper with no row has NOT BEEN CHECKED, and every surface says exactly that: "not checked" is never drawn as "not retracted".
Crossref's word never overwrites the PubMed record's class: the two are shown side by side, each with its source and date.

THE BOUNDS. ``MAX_DOIS`` per click (the oldest-checked and never-checked first); a pause of ``PAUSE_S`` between requests keeps
the run under Crossref's public-pool limit of five single-record requests a second, one at a time; each answer is read under
``MAX_ANSWER_BYTES``. A DOI whose characters cannot be sent as a plain path (the guarded session refuses ``%`` in a path) is
skipped and COUNTED, never guessed at.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from src.ingest import kill_switch_active
from src.ingest.fetch_verdict import NETWORK_REFUSED

CROSSREF_HOST = "api.crossref.org"
CROSSREF_HOSTS = (CROSSREF_HOST,)
CROSSREF_PATHS = ("/v1/works/",)
WORKS_BASE = "https://" + CROSSREF_HOST + CROSSREF_PATHS[0]
#: A generic client name: no version, no address, no contact detail (R1004).
USER_AGENT = "OpenOmniscience"

#: DOIs asked per click, and the default.
DEFAULT_DOIS = 200
MAX_DOIS = 1000
#: Seconds between two requests: four a second, under the public pool's five.
PAUSE_S = 0.25
#: One work's JSON record; a large one is tens of kilobytes.
MAX_ANSWER_BYTES = 4 * 1024 * 1024

OUTCOMES = ("retracted", "notice", "none_listed", "not_in_crossref", "failed")
#: Crossref update types that mean the paper no longer stands as published.
RETRACTION_TYPES = frozenset({"retraction", "withdrawal", "removal", "partial_retraction"})

#: The DOIs sent as a plain path: what normalise_id leaves, minus anything the guarded session would refuse or that would change the
#: path's meaning (``%``, ``?``, ``#``, a backslash, a space).
_SENDABLE = re.compile(r"10\.[0-9]{4,9}/[a-z0-9._;()/:+\-]+")
_DATE_PARTS_OK = re.compile(r"[0-9]{4}(-[0-9]{2}(-[0-9]{2})?)?")

CONSENT = (
    "Asks api.crossref.org whether the papers kept here were retracted or corrected (Crossref's notices, Retraction Watch's "
    "included). The DOIs of those papers leave your computer, one request each: they show which papers your articles cite. "
    "Crossref also sees this computer's internet address and the time of each request. "
    "No key, no name and no contact detail is sent."
)
CAVEAT = (
    "Crossref lists the retractions and notices publishers and Retraction Watch report to it. A paper with none listed may still "
    "be retracted; a paper never checked is not checked, not cleared."
)


class AnswerRefused(ValueError):
    """An answer this check will not read: past its byte cap. Names a size, never a URL."""


#: A path segment made of dots (``.``, ``..``, ``..;x``): a client or a server may resolve it, so the path asked would not be
#: this DOI's and Crossref's answer about ANOTHER work would be filed under it (review of #2670).
_DOT_SEGMENT = re.compile(r"\.+(;.*)?")


def sendable(doi: str) -> bool:
    """Whether a normalised DOI can be asked for as a plain path, exactly as written. One that cannot is skipped and counted."""
    if not _SENDABLE.fullmatch(doi or "") or doi.endswith("/") or "//" in doi:
        return False
    return not any(_DOT_SEGMENT.fullmatch(seg) for seg in doi.split("/"))


def _date(entry: dict) -> str | None:
    """The notice's date, or None for any shape this does not expect: a date it cannot read never costs the answer."""
    try:
        parts = entry["updated"]["date-parts"][0]
        nums = [int(p) for p in parts if p is not None][:3]
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None
    if not nums:
        return None
    text = "-".join([f"{nums[0]:04d}", *(f"{n:02d}" for n in nums[1:])])
    return text if _DATE_PARTS_OK.fullmatch(text) else None


def _clean(value: Any, limit: int) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text[:limit] if text and all(c.isprintable() for c in text) else None


#: Notices kept per answer. Every entry decides the outcome; only this many are stored (retractions first).
MAX_NOTICES = 50


def read_answer(status: int, body: bytes, doi: str) -> tuple[str, list[dict]]:
    """The outcome and the notices of one answer about ``doi``. Pure: the whole rule of what counts as retracted is here.

    Only a well-formed answer ABOUT THIS DOI can say ``none_listed``: a body that is not Crossref's work record, names another
    DOI, carries ``updated-by`` in a shape not expected, or holds an entry that cannot be read, is ``failed`` -- "not
    checked" -- never "none listed", which would read as cleared (review of #2670). A 404 is ``not_in_crossref``, which also
    reads "not checked there" on every surface; its body is not read (the bounded read leaves an error body unread), so a
    404 from something else in the path cannot be told apart, and the store never lets a 404 replace an earlier answer.
    """
    if status == 404:
        return "not_in_crossref", []
    if status != 200:
        return "failed", []
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):  # a deeply nested body raises RecursionError
        return "failed", []
    if not isinstance(data, dict) or data.get("status") != "ok" or data.get("message-type") != "work":
        return "failed", []
    message = data.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("DOI"), str) or message["DOI"].strip().lower() != doi:
        return "failed", []
    entries = message.get("updated-by", [])
    if not isinstance(entries, list):
        return "failed", []
    notices: list[dict] = []
    for e in entries:
        kind = (_clean(e.get("type"), 40) or "").lower().replace("-", "_").replace(" ", "_") if isinstance(e, dict) else ""
        if not kind:
            return "failed", []  # an entry that cannot be read may be the retraction: never let it vanish into "none listed"
        notice_doi = (_clean(e.get("DOI"), 300) or "").lower() or None
        notices.append({
            "type": kind,
            "source": (_clean(e.get("source"), 40) or "").lower() or None,
            "date": _date(e),
            "record_id": _clean(e.get("record-id"), 40),
            "notice_doi": notice_doi if notice_doi and notice_doi.startswith("10.") else None,
        })
    notices.sort(key=lambda n: n["type"] not in RETRACTION_TYPES)  # stable: retractions first, else Crossref's order
    if any(n["type"] in RETRACTION_TYPES for n in notices):
        return "retracted", notices[:MAX_NOTICES]
    if notices:
        return "notice", notices[:MAX_NOTICES]
    return "none_listed", []


def _unreadable_why(body: bytes, doi: str) -> str:
    """The class stored for a 200 that ``read_answer`` refused: an alias DOI's answer (it names the prime DOI) is said as such."""
    try:
        message = json.loads(body.decode("utf-8")).get("message")
        other = message.get("DOI") if isinstance(message, dict) else None
    except (ValueError, UnicodeDecodeError, RecursionError, AttributeError):
        return "unreadable answer"
    if isinstance(other, str) and other.strip().lower() != doi:
        return "answer names another DOI"
    return "unreadable answer"


def _session() -> Any:
    from src.safety.fetcher import guarded_session

    return guarded_session(user_agent=USER_AGENT, allowed_hosts=CROSSREF_HOSTS, allowed_path_prefixes=CROSSREF_PATHS)


def _ask(session: Any, doi: str) -> tuple[int, bytes]:
    from src.stats.fetch import BodyTooLarge, _bounded_get

    if kill_switch_active():
        raise RuntimeError(NETWORK_REFUSED)
    try:
        resp = _bounded_get(session, WORKS_BASE + doi, max_chars=MAX_ANSWER_BYTES // 4)
    except BodyTooLarge:
        raise AnswerRefused(f"the answer went past {MAX_ANSWER_BYTES} bytes; reading stopped") from None
    status = int(resp.status_code)
    return status, (bytes(resp.content) if status == 200 else b"")


#: Statuses that mean "slow down": the run ends, named, and the DOIs not yet asked are not charged.
_THROTTLED = (429, 503)
#: Failed requests in a row that end the run: no answer, or an answer that is not a readable record (a 5xx, a 403 from a
#: firewall, a maintenance page). Crossref or the path to it is down; the rest would only be stamped "failed".
MAX_FAILURES_IN_A_ROW = 3

#: R768/R772: a run stopped by a transport change, by its reason (anything else is the settings that could not be read).
_TRANSPORT_ERRORS = {"protected": "protected_mode", "unprotected": "protected_mode_off", "proxy": "proxy_changed"}


def run_check(
    dois: int = DEFAULT_DOIS,
    *,
    progress: Callable[[int, int, str], None] = lambda done, total, detail: None,
    stopping: Callable[[], bool] = lambda: False,
    session: Any = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """One consented click: ask Crossref about the next ``dois`` DOIs of kept papers, never-checked first, then oldest-checked.

    Each answer is stored as soon as it is read, so a run that stops keeps what it learned. A failed request is stored as
    ``failed`` (its class named, never a URL), which reads "not checked"; ``MAX_FAILURES_IN_A_ROW`` of them in a row end the
    run, named. A throttle (429/503), airplane mode or a transport change ends the run at once, named, and is charged to no
    DOI. A "not found" for a DOI Crossref answered before keeps that answer and is counted as ``not_found_kept``.
    """
    from src.medical import store as M
    from src.versioned import store

    dois = max(1, min(int(dois), MAX_DOIS))
    if kill_switch_active():
        raise RuntimeError(NETWORK_REFUSED)
    if not store.lane_path(M.LANE).exists():
        return {"asked": 0, "todo": 0, "unsendable": 0, "by_outcome": {}, "stopped": False, "failed": None}
    store.create_lane(M.LANE)  # idempotent: the checks table exists before it is read
    with store.lane_session(M.LANE) as s:
        todo, unsendable = M.retraction_todo(s, sendable)
    todo = todo[:dois]
    http = session if session is not None else _session()
    from src.safety.fetcher import TransportUnavailable
    from src.safety.transport_watch import TransportStopped, stop_reason_of, stop_text_of

    by_outcome: dict[str, int] = {}
    asked = 0
    failed: dict | None = None
    in_a_row = 0
    for i, doi in enumerate(todo, start=1):
        if stopping():
            break
        if i > 1:
            sleep(PAUSE_S)
        progress(i, len(todo), "asking Crossref")
        error_class = None
        try:
            status, body = _ask(http, doi)
            if status in _THROTTLED:
                # Crossref asked us to slow down (or is overloaded): stop, named; this DOI and the rest are not charged.
                failed = {"error": "rate_limited", "reason": f"Crossref answered HTTP {status}; the run stopped and the rest were not asked"}
                break
            outcome, notices = read_answer(status, body, doi)
            if outcome == "failed":
                error_class = f"HTTP {status}" if status != 200 else _unreadable_why(body, doi)
                in_a_row += 1  # an answer that is not a record is a failure too: a run of them ends the run
            else:
                in_a_row = 0
        except TransportStopped as exc:
            failed = {"error": _TRANSPORT_ERRORS.get(stop_reason_of(exc), "settings_unreadable"), "reason": stop_text_of(exc)}
            break
        except TransportUnavailable:
            # Protected mode with no usable proxy: nothing was sent, and nothing would be for the next DOI either.
            failed = {"error": "protected_mode_no_proxy", "reason": "protected mode is on and no proxy is usable; nothing was sent"}
            break
        except Exception as exc:  # noqa: BLE001 - recorded on the DOI's row by class, and the run goes on
            if kill_switch_active():
                failed = {"error": "airplane_mode", "reason": NETWORK_REFUSED}
                break
            outcome, notices, error_class = "failed", [], type(exc).__name__
            in_a_row += 1
        asked += 1
        with store.lane_session(M.LANE) as s:
            kept = M.record_retraction_check(s, doi, outcome, notices, error_class=error_class, checked_at=datetime.now(UTC))
            s.commit()
        counted = "not_found_kept" if kept and outcome == "not_in_crossref" else outcome
        by_outcome[counted] = by_outcome.get(counted, 0) + 1
        if in_a_row >= MAX_FAILURES_IN_A_ROW:
            failed = {"error": "unreachable", "reason": f"{in_a_row} requests in a row failed; the run stopped and the rest were not asked"}
            break
    return {
        "asked": asked,
        "todo": len(todo),
        "unsendable": unsendable,
        "by_outcome": by_outcome,
        "stopped": stopping() and asked < len(todo),
        "failed": failed,
    }
