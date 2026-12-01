"""The keyword-view note while the re-index window is open (row 534, R877).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

While the post-import drain runs, the R825 window has dropped the keyword indexes the slow keyword views lean on, and
R877 keeps it that way (keeping the covering index cost the drain 11.6%). So those views say so: every keyword view
that can be slow adds ``"rebuilding": {"done": n, "total": m}`` while the window marker (``derived_meta``
``bulk_build_open``) is set, and the page shows a note before the figures arrive.

* ``done`` and ``total`` are the drain job's own article counts, the ones the task manager shows. While the background
  heal rebuilds the indexes the field is ``{}``: the note without a progress line, never a zero or a figure from an
  earlier run. While NOTHING rebuilds them (row 567: an import holds the machine, the storage guard holds, the room
  was short, the last rebuild failed, or the next retry has not come) the field is ``{"waiting": reason}`` with one of
  ``bulk_build.WAIT_REASONS``, and the page says why it waits, never that figures are being rebuilt.
* An unreadable marker shows no note: a read that failed cannot support the claim that figures are being rebuilt.
  (``bulk_build.read_state`` degrades the other way, toward OPEN, because its caller heals indexes.)
* The read is one primary-key lookup of a one-row table, through the request's own pooled session. It takes no write
  lock and opens no write transaction, so a keyword view polling during the drain never holds the drain's writer.

Row 546 (R879): while the marker is set, a keyword view's read is given 5 seconds (:data:`WINDOW_READ_DEADLINE_S`).
A read that does not finish in them answers "not read yet" (:class:`WindowNotRead`, a 503 whose detail says
``not_read``) with the note: never partial figures, never zeros, never an earlier answer. The page then offers ONE
button that asks the same view with ``read_now=1``: that read runs under the ordinary statement deadline, as it would
outside the window, and identical button reads share one compute. Outside the window nothing here changes anything.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

_LOG = logging.getLogger(__name__)

#: The drain job's kind (src/api/backup_v2.py ``_REINDEX_RESUME_JOB``).
DRAIN_JOB = "reindex-resume"

#: Row 546 (R879): how long a keyword view may read while the window is open before it answers "not read yet".
WINDOW_READ_DEADLINE_S = 5.0

#: The English of the "not read" line (x12 in the locale files; the page draws its own translation).
NOT_READ_TEXT = "These figures were not read yet."

#: The read mode of the keyword view running on this thread: None outside the window, "window" for a read the window
#: bounds to WINDOW_READ_DEADLINE_S, "now" for the one read a click asked for. A ContextVar, so it is the request's own
#: and never leaks into another request on a reused worker thread (the setter resets it on the way out).
_MODE: ContextVar[str | None] = ContextVar("oo_window_read_mode", default=None)


class WindowNotRead(Exception):  # noqa: N818 - named for what the reader is told, like StatementTimeout
    """A keyword read the open window bounded did not finish in time (or could not start): its figures were not read."""


def read_mode() -> str | None:
    """``None`` (outside the window), ``"window"`` or ``"now"``."""
    return _MODE.get()


@contextmanager
def window_read(now: bool) -> Iterator[None]:
    """Mark the keyword read running inside this block as a window read (bounded) or the clicked read (``now``)."""
    token = _MODE.set("now" if now else "window")
    try:
        yield
    finally:
        _MODE.reset(token)


def deadline_seconds(default: float | None) -> float | None:
    """The statement deadline for a keyword read: ``default`` (the caller's, None meaning the process default) unless
    this is a bounded window read, which gets at most WINDOW_READ_DEADLINE_S, even where the process default is off."""
    if _MODE.get() != "window":
        return default
    if default is None:
        from src.database.maintenance import _deadline_seconds

        default = _deadline_seconds()
    if not default or default <= 0:
        return WINDOW_READ_DEADLINE_S
    return min(float(default), WINDOW_READ_DEADLINE_S)


def not_read_detail(note: dict[str, int | str] | None) -> dict[str, Any]:
    """The 503 detail of a read the window stopped: the line, the flag the page keys on, and the note's counts."""
    return {"error": NOT_READ_TEXT, "not_read": True, "rebuilding": note or {}}


def _drain_counts() -> dict[str, int]:
    """``{"done", "total"}`` of the running drain, or ``{}`` when none runs or its total is not known yet."""
    try:
        from src.jobs.background import get_job

        job = get_job(DRAIN_JOB)
        if job is None:
            return {}
        st = job.status()
    except Exception:  # noqa: BLE001 - the note never fails a view
        return {}
    total = st.get("total") or 0
    if not st.get("running") or total <= 0:
        return {}
    done = max(0, min(int(st.get("done") or 0), int(total)))
    return {"done": done, "total": int(total)}


def rebuilding(session: Session) -> dict[str, int | str] | None:
    """The ``rebuilding`` value while the window marker is set, else None. Never raises."""
    from src.analytics.bulk_build import BULK_BUILD_KEY

    try:
        # A plain SELECT on the request's session: no ORM identity map (a cached row would outlive the marker),
        # no write, no gate.
        row = session.execute(
            text("SELECT 1 FROM derived_meta WHERE key = :k LIMIT 1"), {"k": BULK_BUILD_KEY}
        ).first()
    except Exception as exc:  # noqa: BLE001 - unreadable: no claim either way, so no note
        _LOG.debug("window note: marker unreadable (%s)", type(exc).__name__)
        return None
    if row is None:
        return None
    # Row 567: "being rebuilt" only while something rebuilds. The drain gives its counts; the background heal gives no
    # counts ({}); with nothing running the note says why it waits, never that it is being rebuilt.
    from src.analytics import bulk_build

    who = bulk_build._running_rebuilder()
    if who == "drain":
        return dict(_drain_counts())
    if who == "heal":
        return {}
    return {"waiting": bulk_build.waiting_reason()}


def with_note(session: Session, payload: Any) -> Any:
    """``payload`` with ``rebuilding`` added while the window is open. A copy, never the cached dict itself: the
    note is read on every request, so a cached answer never carries a note from the time it was computed."""
    if not isinstance(payload, dict):
        return payload
    note = rebuilding(session)
    if note is None:
        if "rebuilding" in payload:
            payload = {k: v for k, v in payload.items() if k != "rebuilding"}
        return payload
    return {**payload, "rebuilding": note}
