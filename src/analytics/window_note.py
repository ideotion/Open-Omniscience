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
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

_LOG = logging.getLogger(__name__)

#: The drain job's kind (src/api/backup_v2.py ``_REINDEX_RESUME_JOB``).
DRAIN_JOB = "reindex-resume"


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
