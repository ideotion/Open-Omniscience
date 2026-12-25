"""Collecting a country's laws from the publisher's own list (row 1367; R1179).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Two steps, each behind the operator's own click and the one consent popup (invariants #14, #14e, #14f; the routes refuse without
``consent: true``):

1. :func:`read_list` asks the publisher for its list and stores what the list names. No law is read by it.
2. :func:`start` turns collecting on. :func:`collect_due` then reads a few laws per collection pass, inside the same law step that
   tracks single laws, through the one ethical fetcher (robots.txt first, the host's own delay, airplane mode, the proxy).

A law collected here is an ordinary tracked law (``law_documents``: versions, sections, reader, search) with ``watched`` off: this
module asks for it again, about once a month, and the daily tracking of laws picked one by one never sees it. So a library restored
from a backup on another machine collects nothing until collecting is turned on there.

WHAT IS COUNTED. "held of listed": laws whose text is in the library, over the laws the publisher's list named on the day it was read.
A law the list stops naming keeps its text and is said to be no longer listed, never repealed. A law that could not be read keeps
nothing, and the reason and day are kept with the entry.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from src.database.models import LawDocument
from src.law.lane_models import LawCollection, LawListEntry
from src.law.lists import COLLECTIONS, Collection, ListRefusal
from src.monitoring.secret_scrub import log_failure, record_text
from src.versioned.store import create_lane, lane_exists, lane_session

_LOG = logging.getLogger(__name__)

#: ``acts``: titles that name an act or a code. ``all``: everything listed. ``picked``: only what the operator picked. A picked law is
#: collected whatever the scope.
SCOPES: tuple[str, ...] = ("acts", "all", "picked")
#: How the last attempt at one law ended.
OUTCOMES: tuple[str, ...] = ("held", "robots", "no-answer", "not-the-law", "failed")

#: The list is read again about once a week (Q915), a held law about once a month: this publisher offers no list of changes this
#: app has read, so the only way to see an amendment is to read the law again.
LIST_EVERY = timedelta(days=7)
REREAD_EVERY = timedelta(days=30)
#: A law that could not be read waits a day, then two, four and so on up to a month; a publisher that refuses or does not answer is
#: left alone for the pause.
RETRY_AFTER = timedelta(days=1)
RETRY_AT_MOST = timedelta(days=30)
PAUSE_ROBOTS = timedelta(days=1)
PAUSE_NO_ANSWER = timedelta(hours=1)
#: Laws asked for in one pass, the seconds a pass may spend, and the failures in a row that end it.
PER_PASS = 25
PASS_SECONDS = 120.0
FAILURES_IN_A_ROW = 3


#: What an entry says from the moment its law is asked for until the reading ends.
_STARTED = "this reading was started and has not ended"
#: A reading this young is still going on, so no screen calls it a failure; an older one was ended by a crash.
_STILL_READING = timedelta(minutes=10)


class CollectError(ValueError):
    """The request cannot be carried out as asked; the message is shown to the operator."""


def _now() -> datetime:
    return datetime.now(UTC)


def _has_lists() -> bool:
    """Are the two tables there? A law.db written by an earlier version has none until its next write (a law check, an import or a list
    reading) adds them, empty: until then there is no collection, and nothing is written to find that out."""
    if not lane_exists("law"):
        return False
    with lane_session("law") as lane:
        found = inspect(lane.connection())
        return all(found.has_table(t.__tablename__) for t in (LawCollection, LawListEntry))


def _on_host(coll: Collection) -> Callable[[str], bool]:
    """Keeps a request, and every redirect it is answered with, on the publisher the operator agreed to ask, over https."""

    def allowed(url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc.lower() == coll.host

    return allowed


def _definition(key: str) -> Collection:
    found = COLLECTIONS.get(key)
    if found is None:
        raise CollectError("This build has no reader for that publisher's list.")
    return found


def _aware(moment: datetime | None) -> datetime | None:
    return moment.replace(tzinfo=UTC) if moment is not None and moment.tzinfo is None else moment


def _row(lane: Session, key: str) -> LawCollection:
    row = lane.execute(select(LawCollection).where(LawCollection.key == key)).scalar_one_or_none()
    if row is None:
        row = LawCollection(key=key, collecting=False, scope="acts")
        lane.add(row)
        lane.flush()
    return row


def _robots_pause(said: str) -> timedelta:
    """How long to leave the publisher alone after its robots.txt stopped a request: a day, but an hour where nothing answered at all.
    Through a proxy that is down for a moment, robots.txt is the first thing that cannot be read."""
    from src.law.track import _no_answer_text

    return PAUSE_NO_ANSWER if _no_answer_text(said) else PAUSE_ROBOTS


# --------------------------------------------------------------------------- #
#  1. The publisher's list
# --------------------------------------------------------------------------- #
def read_list(fetcher, key: str, *, now: datetime | None = None) -> dict:
    """Ask the publisher for its list and store it. ``{"status": "read" | "held-back" | "error", ...}``; never raises for a fetch.

    A list with less than half of the laws the last one named is held back until a second reading gives the same one: a list cut
    short would otherwise say of thousands of laws that the publisher no longer lists them.
    """
    from src.ingest import (
        CrawlDelayDeferred,
        RobotsDisallowed,
        RobotsUnavailable,
        TransportChanged,
        kill_switch_active,
        kill_switch_engaged_since,
        kill_switch_epoch,
    )

    coll = _definition(key)
    stamp = now or _now()
    if kill_switch_active():
        return {"status": "error", "offline": True, "detail": "airplane mode is on"}
    create_lane("law")

    def failed(detail: str, *, pause: timedelta | None = None) -> dict:
        with lane_session("law") as lane:
            row = _row(lane, key)
            row.list_tried_at = stamp
            row.list_error = detail[:255]
            if pause is not None:
                row.paused_until, row.pause_reason = stamp + pause, detail[:255]
        return {"status": "error", "detail": detail}

    def ended_here() -> dict | None:
        """Airplane mode, turned on since the request began: the reader's own act, never the publisher's failure."""
        if kill_switch_active() or kill_switch_engaged_since(epoch):
            return {"status": "error", "offline": True, "released": not kill_switch_active(), "detail": "airplane mode was turned on while the list was asked for"}
        return None

    epoch = kill_switch_epoch()
    try:
        result = fetcher.fetch(coll.list_url, require_html=False, keep_bytes=True, redirect_scope=_on_host(coll))
    except CrawlDelayDeferred as exc:
        return {"status": "deferred", "detail": record_text(exc)}  # the host asked us to wait: not a failure, nothing recorded
    except TransportChanged as exc:
        return {"status": "error", "offline": True, "fetch_mode_changed": True, "detail": record_text(exc, limit=250)}
    except (RobotsDisallowed, RobotsUnavailable) as exc:
        said = record_text(exc, limit=250)
        return ended_here() or failed(said, pause=_robots_pause(said))
    except Exception as exc:  # noqa: BLE001 - FetchError, a connection cut in the middle of the list, or anything else: recorded and paused
        return ended_here() or failed(record_text(exc, limit=250), pause=PAUSE_NO_ANSWER)
    raw = getattr(result, "raw_content", None)
    data = bytes(raw) if raw is not None else str(result.content or "").encode()
    with lane_session("law") as lane:
        _row(lane, key).list_tried_at = stamp  # before it is parsed: a file that ends the app is not asked for again at the next start
    try:
        parsed = coll.parse(data)
    except ListRefusal as exc:
        return failed(record_text(exc, limit=250))
    except Exception as exc:  # noqa: BLE001 - a list no reader expected is a failed reading, recorded like one
        log_failure(_LOG, f"law collection {key}: the list could not be read", exc, level=logging.WARNING)
        return failed(record_text(exc, typed=True, limit=250))
    digest = hashlib.sha256("\n".join(sorted(law.key for law in parsed.laws)).encode()).hexdigest()

    with lane_session("law") as lane:
        row = _row(lane, key)
        row.list_tried_at = stamp
        if row.list_count and len(parsed.laws) * 2 < row.list_count and row.short_list_hash != digest:
            row.short_list_hash = digest
            row.list_error = f"the list named {len(parsed.laws)} laws where the last one named {row.list_count}; it counts once a second reading agrees"
            return {"status": "held-back", "detail": row.list_error, "listed": len(parsed.laws)}
        entries = {e.entry_key: e for e in lane.execute(select(LawListEntry).where(LawListEntry.collection_key == key)).scalars()}
        added = 0
        for law in parsed.laws:
            entry = entries.pop(law.key, None)
            if entry is None:
                lane.add(LawListEntry(collection_key=key, entry_key=law.key, title=law.title, kind=law.kind, first_listed_at=stamp))
                added += 1
                continue
            entry.title, entry.kind, entry.unlisted_at = law.title, law.kind, None
        gone = 0
        for entry in entries.values():
            if entry.unlisted_at is None:
                entry.unlisted_at = stamp
                gone += 1
        row.list_read_at, row.list_count, row.list_error, row.short_list_hash = stamp, len(parsed.laws), None, None
        row.paused_until = row.pause_reason = None
    return {"status": "read", "listed": len(parsed.laws), "added": added, "no_longer_listed": gone, "unreadable": parsed.unreadable}


# --------------------------------------------------------------------------- #
#  2. The operator's choice
# --------------------------------------------------------------------------- #
def start(key: str, scope: str, *, now: datetime | None = None) -> None:
    """Turn collecting on (the route has checked ``consent``). Refused before the list was read: nobody agrees to an unknown number."""
    _definition(key)
    if scope not in SCOPES:
        raise CollectError("Choose what to collect: acts and codes, everything listed, or only the laws you pick.")
    if not _has_lists():
        raise CollectError("Read the publisher's list first.")
    with lane_session("law") as lane:
        row = _row(lane, key)
        if row.list_read_at is None:
            raise CollectError("Read the publisher's list first.")
        row.collecting, row.scope, row.consent_at = True, scope, now or _now()


def stop(key: str) -> None:
    """Turn collecting off. What was collected stays; nothing more is asked of the publisher."""
    _definition(key)
    if _has_lists():
        with lane_session("law") as lane:
            _row(lane, key).collecting = False


def pick(key: str, entry_key: str, picked: bool) -> None:
    """Pick one listed law, or take the pick back. Asks nothing of the network: a picked law is read once collecting is on."""
    _definition(key)
    entry = None
    if _has_lists():
        with lane_session("law") as lane:
            entry = lane.execute(
                select(LawListEntry).where(LawListEntry.collection_key == key, LawListEntry.entry_key == entry_key)
            ).scalar_one_or_none()
            if entry is not None:
                entry.picked = bool(picked)
    if entry is None:
        raise CollectError("The publisher's list names no such law.")


# --------------------------------------------------------------------------- #
#  3. What is held
# --------------------------------------------------------------------------- #
def _key_of(coll: Collection, url: str | None) -> str | None:
    """The list's own name for the law at this address of the publisher (Germany: the folder), whichever page of it was tracked."""
    prefix = f"https://{coll.host}/"
    if not url or not url.startswith(prefix):
        return None
    return url[len(prefix) :].split("/", 1)[0] or None


def held_documents(session: Session, coll: Collection) -> dict[str, dict]:
    """The laws of this publisher whose text is in the library, by the list's name for them. Reads no text.

    Held means the law itself: the publisher's data file, or its page carrying the whole law while that page is tracked. A page of one
    section or a table of contents, tracked by hand, is not the law it belongs to."""
    out: dict[str, dict] = {}
    by_file: set[str] = set()
    rows = session.query(
        LawDocument.id, LawDocument.url, LawDocument.watched, LawDocument.last_checked_at, LawDocument.last_size,
    ).filter(LawDocument.url.startswith(f"https://{coll.host}/", autoescape=True), LawDocument.baseline_text.isnot(None))
    for doc_id, url, watched, checked, size in rows:
        name = _key_of(coll, url)
        if name and url != coll.law_url(name) and not (watched and coll.whole_page.fullmatch(urlsplit(url).path)):
            continue
        if name and url == coll.law_url(name):
            by_file.add(name)
        if name and (name not in out or watched):
            out[name] = {"id": doc_id, "url": url, "watched": bool(watched), "checked_at": _aware(checked), "size": size}
    for name, have in out.items():
        have["by_file"] = name in by_file  # read from the publisher's data file here, by the reader a collection uses
    return out


def _in_scope(kind: str, picked: bool, scope: str) -> bool:
    return picked or scope == "all" or (scope == "acts" and kind == "act")


# --------------------------------------------------------------------------- #
#  4. One pass
# --------------------------------------------------------------------------- #
def _outcome_of(res: dict) -> str:
    if res.get("status") in ("baseline", "changed", "unchanged", "reverted", "re-extracted", "moved", "duplicate"):
        return "held"
    if res.get("robots") == "blocked":
        return "robots"
    if res.get("no_answer") or res.get("robots"):  # "unread": the site gave no robots.txt, so nothing may be asked of it
        return "no-answer"
    from src.law.track import _no_answer_text

    if res.get("status") == "error" and _no_answer_text(res.get("detail")):  # also while other sites answer: this one is asked again in an hour
        return "no-answer"
    return "not-the-law" if res.get("status") == "empty" else "failed"


def _queue(session: Session, coll: Collection, row: LawCollection, entries: list[LawListEntry], now: datetime) -> list[tuple[str, str, str]]:
    """``(entry_key, title, url)`` to ask for, in order: laws never asked for (picked first, then as listed), held ones due again, and
    last the ones whose last attempt failed, so a law nobody can read never keeps the others waiting."""
    held = held_documents(session, coll)
    first = datetime.min.replace(tzinfo=UTC)
    out: list[tuple[tuple, tuple[str, str, str]]] = []
    for e in entries:
        if e.unlisted_at is not None or not _in_scope(e.kind, e.picked, row.scope):
            continue
        item = (e.entry_key, e.title, coll.law_url(e.entry_key))  # never an address read back from the file: always this publisher
        have = held.get(e.entry_key)
        asked = _aware(e.asked_at)
        failed = asked is not None and e.outcome not in (None, "held")
        if failed and now - asked < min(RETRY_AFTER * 2 ** min(max(e.failed_in_a_row - 1, 0), 10), RETRY_AT_MOST):  # type: ignore[operator]
            continue
        if have is None:
            out.append(((2, 0, asked) if failed else (0, int(not e.picked), first, e.id), item))
        elif not have["watched"] and have["url"] == item[2] and (failed or have["checked_at"] is None or now - have["checked_at"] >= REREAD_EVERY):
            out.append(((2 if failed else 1, 0, asked if failed else have["checked_at"] or first), item))
    return [item for _order, item in sorted(out, key=lambda x: x[0])]


def _collect_one(session: Session, fetcher, coll: Collection, item: tuple[str, str, str], extractor) -> dict:
    """Read one law through the tracker. A law that gave no text leaves no document behind; one that was there before stays."""
    from src.law.track import track_document

    entry_key, title, url = item
    doc = session.query(LawDocument).filter(LawDocument.url == url).first()
    # or left by a pass that a crash ended: a row in every way like the ones made below, so never one a person added
    ours = doc is None or (not doc.watched and doc.title == title and doc.official_url == coll.page_url(entry_key) and bool(doc.consolidated))
    if doc is None:
        doc = LawDocument(
            jurisdiction=coll.jurisdiction, country=coll.country, language=coll.language, title=title, url=url,
            official_url=coll.page_url(entry_key), category="legislation", consolidated=True, watched=False,
        )
        session.add(doc)
        session.commit()
    doc_id = doc.id
    try:
        return track_document(session, fetcher, doc, extractor=extractor, only_format=coll.act_format, redirect_scope=_on_host(coll))
    finally:
        session.rollback()  # whatever a failure left half done; a good read has committed already
        left = session.get(LawDocument, doc_id)
        if ours and left is not None and left.baseline_text is None and not left.watched:  # watched: a person followed it meanwhile
            session.delete(left)
            session.commit()


def _record(key: str, entry_key: str, outcome: str, detail: str | None, now: datetime) -> None:
    with lane_session("law") as lane:
        entry = lane.execute(select(LawListEntry).where(LawListEntry.collection_key == key, LawListEntry.entry_key == entry_key)).scalar_one_or_none()
        if entry is not None:
            entry.asked_at, entry.outcome, entry.detail = now, outcome, (detail or None) and str(detail)[:255]
            if outcome == "held":  # a failure was counted when the attempt was opened
                entry.failed_in_a_row = 0


def _open_attempt(key: str, entry_key: str, now: datetime) -> tuple:
    """Say the law was tried BEFORE it is asked for: a file that ends the app then waits its day like any other failure, and is not the
    first one asked for at every start. What the entry said before is returned, for an attempt that turns out not to be one."""
    with lane_session("law") as lane:
        entry = lane.execute(select(LawListEntry).where(LawListEntry.collection_key == key, LawListEntry.entry_key == entry_key)).scalar_one()
        before = (entry.asked_at, entry.outcome, entry.detail, entry.failed_in_a_row or 0)
        entry.asked_at, entry.outcome, entry.detail = now, "failed", _STARTED
        entry.failed_in_a_row = before[3] + 1
        return before


def _close_attempt(key: str, entry_key: str, before: tuple) -> None:
    with lane_session("law") as lane:
        entry = lane.execute(select(LawListEntry).where(LawListEntry.collection_key == key, LawListEntry.entry_key == entry_key)).scalar_one()
        entry.asked_at, entry.outcome, entry.detail, entry.failed_in_a_row = before


def _has_failed(outcome: str | None, detail: str | None, asked_at: datetime | None, now: datetime) -> bool:
    if outcome in (None, "held"):
        return False
    asked = _aware(asked_at)
    return not (detail == _STARTED and asked is not None and now - asked < _STILL_READING)


def _still_on(key: str) -> bool:
    with lane_session("law") as lane:
        return bool(_row(lane, key).collecting)


def _pause(key: str, wait: timedelta, reason: str, now: datetime) -> None:
    with lane_session("law") as lane:
        row = _row(lane, key)
        row.paused_until, row.pause_reason = now + wait, reason[:255]


def _collect(session: Session, fetcher, coll: Collection, *, limit: int, seconds: float, extractor, now: datetime | None) -> dict:
    from src.ingest import kill_switch_active, kill_switch_engaged_since, kill_switch_epoch

    tally = {"asked": 0, "held": 0, "changed": 0, "failed": 0}
    stamp = now or _now()
    with lane_session("law") as lane:
        row = _row(lane, coll.key)
        if not row.collecting or (row.paused_until is not None and _aware(row.paused_until) > stamp):  # type: ignore[operator]
            return tally
        due = row.list_read_at is None or stamp - _aware(row.list_read_at) >= LIST_EVERY  # type: ignore[operator]
        tried = _aware(row.list_tried_at)
        due = due and (tried is None or stamp - tried >= RETRY_AFTER)
    if due:
        got = read_list(fetcher, coll.key, now=now)
        tally["list_read"] = int(got["status"] == "read")
        if got["status"] == "error":
            tally["list_error"] = 1
            return tally  # airplane mode, or the pause the refusal has just set
    with lane_session("law") as lane:
        row = _row(lane, coll.key)
        entries = list(lane.execute(select(LawListEntry).where(LawListEntry.collection_key == coll.key)).scalars())
        queue = _queue(session, coll, row, entries, stamp)
    began, in_a_row = time.monotonic(), 0
    for item in queue[: max(0, limit)]:
        if kill_switch_active() or time.monotonic() - began > seconds or not _still_on(coll.key):  # Stop collecting, pressed meanwhile
            break
        epoch = kill_switch_epoch()
        before = _open_attempt(coll.key, item[0], now or _now())
        try:
            res = _collect_one(session, fetcher, coll, item, extractor)
        except Exception as exc:  # noqa: BLE001 - one bad law must not end the pass, and it waits its day like any other failure
            log_failure(_LOG, f"law collection {coll.key}: the reading of one law failed", exc, level=logging.WARNING)
            session.rollback()
            res = {"status": "error", "detail": record_text(exc, typed=True)}
        if res.get("offline") or res.get("status") == "deferred" or (res.get("status") == "error" and kill_switch_engaged_since(epoch)):
            _close_attempt(coll.key, item[0], before)
            break  # nothing was asked, or the host asked us to wait: neither is this law's failure
        outcome = _outcome_of(res)
        tally["asked"] += 1
        _record(coll.key, item[0], outcome, None if outcome == "held" else res.get("detail"), now or _now())
        if outcome == "held":
            in_a_row = 0
            tally["held"] += int(res["status"] == "baseline")
            tally["changed"] += int(res["status"] == "changed" or bool(res.get("went_back")))
            continue
        tally["failed"] += 1
        in_a_row += 1
        if outcome == "no-answer":
            said = str(res.get("detail") or outcome)
            _pause(coll.key, _robots_pause(said) if res.get("robots") else PAUSE_NO_ANSWER, said, now or _now())
            break
        if in_a_row >= FAILURES_IN_A_ROW:
            wait = PAUSE_ROBOTS if outcome == "robots" else PAUSE_NO_ANSWER
            _pause(coll.key, wait, f"{in_a_row} laws in a row could not be read; the last one: {res.get('detail')}", now or _now())
            break
    return tally


def collect_due(
    session: Session, fetcher, *, limit: int = PER_PASS, seconds: float = PASS_SECONDS, extractor=None, now: datetime | None = None
) -> dict:
    """Read a few laws for every collection that is on. ``{}`` when none is. Rides the law step of a collection pass, so
    ``auto_track_law`` off stops it too."""
    if not _has_lists():
        return {}
    with lane_session("law") as lane:
        on = [k for (k,) in lane.execute(select(LawCollection.key).where(LawCollection.collecting.is_(True))) if k in COLLECTIONS]
    if not on:
        return {}
    from src.law.track import _batch_extractor

    extractor = _batch_extractor(extractor)
    out: dict[str, int] = {}
    for key in on:
        for name, n in _collect(session, fetcher, COLLECTIONS[key], limit=limit, seconds=seconds, extractor=extractor, now=now).items():
            out[name] = out.get(name, 0) + n
    return out


# --------------------------------------------------------------------------- #
#  5. What the screen says
# --------------------------------------------------------------------------- #


def _licence(coll: Collection) -> str | None:
    from src.law.catalog import load_legal_catalog, source_for_url

    try:
        return str((source_for_url(coll.list_url, load_legal_catalog()) or {}).get("licence") or "") or None
    except Exception as exc:  # noqa: BLE001 - an unreadable catalogue leaves the licence unsaid, never the page unshown
        log_failure(_LOG, "law collections: catalogue unreadable; licence not shown", exc, level=logging.WARNING)
        return None


def _iso(moment: datetime | None) -> str | None:
    aware = _aware(moment)
    return aware.isoformat() if aware is not None else None


def report(session: Session) -> dict:
    """Every publisher this build can collect from, with what its list named and what is held. Local: nothing is asked."""
    out = []
    for coll in COLLECTIONS.values():
        block: dict[str, Any] = {
            "key": coll.key, "country": coll.country, "language": coll.language, "jurisdiction": coll.jurisdiction, "publisher": coll.publisher, "host": coll.host,
            "list_url": coll.list_url, "licence": _licence(coll), "collecting": False, "scope": "acts", "list_read_at": None,
            "list_tried_at": None, "list_error": None, "paused_until": None, "pause_reason": None, "listed": None,
        }
        out.append(block)
        if not _has_lists():
            continue
        with lane_session("law") as lane:
            row = lane.execute(select(LawCollection).where(LawCollection.key == coll.key)).scalar_one_or_none()
            if row is None:
                continue
            block.update(
                collecting=bool(row.collecting), scope=row.scope, list_read_at=_iso(row.list_read_at), list_tried_at=_iso(row.list_tried_at),
                list_error=row.list_error, paused_until=_iso(row.paused_until), pause_reason=row.pause_reason,
            )
            if row.list_read_at is None:
                continue
            entries = lane.execute(
                select(LawListEntry.entry_key, LawListEntry.kind, LawListEntry.picked, LawListEntry.unlisted_at, LawListEntry.outcome,
                       LawListEntry.detail, LawListEntry.asked_at)
                .where(LawListEntry.collection_key == coll.key)
            ).all()
            scope = row.scope
        held = held_documents(session, coll)
        kinds: dict[str, dict[str, int]] = {}
        listed = listed_held = waiting = unlisted_held = picked_n = 0
        failures: dict[str, int] = {}
        for name, kind, picked, gone, outcome, detail, asked_at in entries:
            have = name in held
            if gone is not None:
                unlisted_held += int(have)
                continue
            listed += 1
            listed_held += int(have)
            picked_n += int(bool(picked))
            k = kinds.setdefault(kind, {"listed": 0, "held": 0})
            k["listed"] += 1
            k["held"] += int(have)
            if not _in_scope(kind, bool(picked), scope):
                continue
            waiting += int(not have)
            if outcome and _has_failed(outcome, detail, asked_at, _now()):
                failures[outcome] = failures.get(outcome, 0) + 1
        sizes = [d["size"] for d in held.values() if d["size"]]
        block.update(
            listed=listed, held=listed_held, waiting=waiting, picked=picked_n, kinds=kinds, failures=failures,
            read_from_file=any(d["by_file"] for d in held.values()), no_longer_listed_held=unlisted_held, average_text_bytes=round(sum(sizes) / len(sizes)) if sizes else None, per_pass=PER_PASS,
        )
    return {"collections": out}


def entries(session: Session, key: str, *, q: str = "", state: str = "all", limit: int = 50, offset: int = 0) -> dict:
    """One page of a publisher's list. ``state``: all | held | missing | failed | unlisted."""
    coll = _definition(key)
    if not _has_lists():
        return {"total": 0, "entries": []}
    held = held_documents(session, coll)
    words = q.casefold().split()
    with lane_session("law") as lane:
        rows = lane.execute(
            select(LawListEntry).where(LawListEntry.collection_key == key).order_by(func.lower(LawListEntry.title), LawListEntry.id)
        ).scalars().all()
        found = []
        for e in rows:
            have = held.get(e.entry_key)
            gone = e.unlisted_at is not None
            failed = _has_failed(e.outcome, e.detail, e.asked_at, _now())
            if gone != (state == "unlisted") or (state == "held" and not have) or (state == "missing" and have) or (state == "failed" and not failed):
                continue
            hay = f"{e.title} {e.entry_key}".casefold()
            if not all(w in hay for w in words):
                continue
            found.append({
                "key": e.entry_key, "title": e.title, "kind": e.kind, "url": coll.law_url(e.entry_key), "page": coll.page_url(e.entry_key), "picked": bool(e.picked),
                "document_id": have["id"] if have else None, "outcome": e.outcome if failed else None, "detail": e.detail if failed else None,
                "asked_at": _iso(e.asked_at), "unlisted_at": _iso(e.unlisted_at),
            })
    if words:  # a law whose title starts with what was typed comes before one that only mentions it
        first = q.strip().casefold()
        found.sort(key=lambda x: not str(x["title"]).casefold().startswith(first))
    return {"total": len(found), "entries": found[offset : offset + limit]}


def collected_ids(session: Session) -> set[int]:
    """The library's law documents that a collection keeps (read again by :func:`collect_due`, not by the daily tracking)."""
    out: set[int] = set()
    if not _has_lists():
        return out
    for coll in COLLECTIONS.values():
        with lane_session("law") as lane:
            names = {n for (n,) in lane.execute(select(LawListEntry.entry_key).where(LawListEntry.collection_key == coll.key))}
        if names:
            out |= {d["id"] for name, d in held_documents(session, coll).items() if name in names and not d["watched"]}
    return out
