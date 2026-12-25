"""Every change of a tracked law, in one query: the new texts, and the returns to an earlier one (row 1531).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``law_revisions`` keeps one row per text of a law, so a law that goes back to a text it had before adds none; that return is a
row of ``law_text_returns``. A list or a count that read only the first table would leave the second kind of change out, so each
of them reads :func:`change_events` instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Integer, String, and_, func, literal, or_, select
from sqlalchemy.orm import aliased

from src.database.models import LawRevision, LawTextReturn
from src.law.track import (
    REORDER_ONLY_DIFF,
    _diff,
    law_change_clause,
    law_flagged_clause,
    law_reorder_clause,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

#: What a change is: a text the law had never had here, or one it had before.
NEW_TEXT = "new"
RETURN = "return"


def change_events():
    """SQL: one row per change, both kinds, with the same columns. No text and no difference is read into a row.

    ``event_id`` is the row's id in its own table (``kind`` says which); ``revision_id`` is the text the law had after the change."""
    news = select(
        literal(NEW_TEXT, String).label("kind"),
        LawRevision.id.label("event_id"),
        LawRevision.id.label("revision_id"),
        LawRevision.document_id.label("document_id"),
        LawRevision.observed_at.label("observed_at"),
        LawRevision.delta_bytes.label("delta_bytes"),
        LawRevision.flag_reasons.label("flag_reasons"),
        LawRevision.content_hash.label("content_hash"),
        # Never NULL, so a reader can negate them.
        func.coalesce(law_flagged_clause(), literal(0, Integer)).label("flagged"),
        law_reorder_clause().label("moved_only"),
        (func.coalesce(LawRevision.diff, "") == REORDER_ONLY_DIFF).label("reorder_only"),
        literal(None, DateTime).label("text_of"),
    ).where(law_change_clause())
    codes = func.coalesce(LawTextReturn.flag_reasons, "")
    returns = select(
        literal(RETURN, String),
        LawTextReturn.id,
        LawTextReturn.revision_id,
        LawTextReturn.document_id,
        LawTextReturn.observed_at,
        LawTextReturn.delta_bytes,
        LawTextReturn.flag_reasons,
        LawRevision.content_hash,
        codes != "",
        or_(("," + codes + ",").contains(",reordered,"), ("," + codes + ",").contains(",moved,")),
        literal(0, Integer),  # its reasons say so: there is no older row to recognise by its difference
        LawRevision.observed_at,  # the day the text it went back to was first read
    ).join(LawRevision, and_(LawRevision.id == LawTextReturn.revision_id, LawRevision.document_id == LawTextReturn.document_id))
    return news.union_all(returns).subquery("law_change_events")


def newest_return_only(events, *, flagged_only: bool = False):
    """SQL: a page that keeps going between two texts would fill a list on its own, so a law's returns are one line, the newest."""
    later = aliased(LawTextReturn)
    newer = select(later.id).where(later.document_id == events.c.document_id, later.observed_at > events.c.observed_at)
    if flagged_only:
        newer = newer.where(func.coalesce(later.flag_reasons, "") != "")
    return or_(events.c.kind == NEW_TEXT, ~newer.exists())


def returns_of(session: Session, document_id: int) -> list:
    """One law's returns, newest first: ``id``, ``observed_at``, ``revision_id``, ``from_revision_id``, ``delta_bytes``,
    ``flag_reasons`` and ``text_of`` (when the text it went back to was first read)."""
    return list(
        session.query(
            LawTextReturn.id, LawTextReturn.observed_at, LawTextReturn.revision_id, LawTextReturn.from_revision_id,
            LawTextReturn.delta_bytes, LawTextReturn.flag_reasons, LawRevision.observed_at.label("text_of"),
        )
        .join(LawRevision, and_(LawRevision.id == LawTextReturn.revision_id, LawRevision.document_id == LawTextReturn.document_id))
        .filter(LawTextReturn.document_id == document_id)
        .order_by(LawTextReturn.observed_at.desc(), LawTextReturn.id.desc())
        .all()
    )


def return_dict(row) -> dict:
    """One return as every payload gives it."""

    def when(at: datetime | None) -> str | None:
        return at.isoformat() if at else None

    return {
        "id": row.id,
        "observed_at": when(row.observed_at),
        "revision_id": row.revision_id,
        "from_revision_id": row.from_revision_id,
        "text_of": when(row.text_of),
        "delta_bytes": row.delta_bytes,
        "flag_reasons": [r for r in (row.flag_reasons or "").split(",") if r],
    }


def return_diff(session: Session, return_id: int) -> dict | None:
    """The words a return removed and added, worked out now from the two stored texts. ``None``: there is no such return."""
    row = session.get(LawTextReturn, return_id)
    if row is None:
        return None
    held = session.query(LawRevision.id, LawRevision.full_text).filter(
        LawRevision.document_id == row.document_id, LawRevision.id.in_([row.revision_id, row.from_revision_id or 0])
    )
    text: dict[int | None, str | None] = dict(held.tuples())
    after, before = text.get(row.revision_id), text.get(row.from_revision_id)
    if after is None or before is None:
        return {"id": row.id, "document_id": row.document_id, "available": False, "diff": ""}
    return {"id": row.id, "document_id": row.document_id, "available": True, "diff": _diff(before, after)}


__all__ = ["NEW_TEXT", "RETURN", "change_events", "newest_return_only", "return_dict", "return_diff", "returns_of"]
