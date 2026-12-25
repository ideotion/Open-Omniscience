"""One reading moment for everything a signed or published file says about the library (row 1525).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A signed file is made from several reads: which articles match, then the articles themselves, a chunk at a time, then
(for the methods appendix) the articles once more. On an ordinary session each read sees the newest state, so an article
rewritten in between (the Wikipedia, law, hazard and statistics lanes rewrite theirs in place), or replaced under the same
id, was signed as a match although it no longer was one. Here every read of the corpus goes through one read-only snapshot
(:mod:`src.database.read_snapshot`), opened at the first read and released before the answer is sent, whatever happened.

The snapshot covers what is read through it. A lane's own store (``wiki.db``, ``osm.db``), the event catalogue and the
weather slices (read over another connection) are read beside it; what a file holds of them, "nothing found" included, is
named in it as read separately (:meth:`SignedRead.record`).

One of these reads at a time (:data:`src.api.export_slots.SIGNED_READ`): while a snapshot is held the write-ahead log cannot
be emptied, and overlapping ones would keep it so without end.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database.maintenance import StatementTimeout, deadline_expired, statement_deadline
from src.reporting.evidence_scope import _scope_deadline_refusal

#: Row 1525: the refusal when the whole read ran past its limit. One fixed sentence, translated by the page.
READ_TIMEOUT = (
    "Reading the library for this file took too long, so nothing was written. "
    "Choose fewer articles or narrow the search, and try again."
)

#: The refusal while another of these reads runs. Translated by the page too.
ANOTHER_READ = (
    "Another evidence file or appendix is being made from your library. "
    "Wait for it to finish, then try again. Nothing was written."
)

_LOG = logging.getLogger(__name__)

_DEFAULT_LIMIT_S = 600.0
#: The least and the most ``OO_EVIDENCE_READ_LIMIT_S`` may ask for: under ten seconds every larger file would be refused, and
#: past an hour one read would keep the write-ahead log growing for longer than any file here needs.
_LIMIT_RANGE_S = (10.0, 3600.0)


def read_limit_s() -> float:
    """The time after which one file's read is refused and its snapshot let go (``OO_EVIDENCE_READ_LIMIT_S``, default 600 s, 10 to
    3600). Checked by SQLite's own handler and between reads: full-text work inside one match can pass it. Never off:
    the write-ahead log cannot be emptied while the snapshot is held, so any other value is the default, and is logged."""
    raw = os.environ.get("OO_EVIDENCE_READ_LIMIT_S", "").strip()
    if not raw:
        return _DEFAULT_LIMIT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    low, high = _LIMIT_RANGE_S
    if low <= value <= high:
        return value
    _LOG.warning("OO_EVIDENCE_READ_LIMIT_S is not a number of seconds from %d to %d; %d is used", low, high, _DEFAULT_LIMIT_S)
    return _DEFAULT_LIMIT_S


@dataclass
class SignedRead:
    """The session every corpus read of one file goes through, and the moment it shows."""

    db: Session
    #: When the snapshot was taken (UTC, ISO 8601, whole seconds): the library as it was then is what the file holds.
    at: str
    #: How far that time can be from the snapshot's own, in seconds: the clock cannot be read in the same instant.
    within_s: int
    #: Whether all reads see one state. False only off SQLite and on a session a test injects.
    one_state: bool
    #: What the file holds that was read from another store, each in plain words.
    separately: list[str] = field(default_factory=list)

    def check(self) -> None:
        """Refuse when the limit has passed: SQLite is only interrupted inside a long statement, not between short ones."""
        if deadline_expired(self.db):
            raise StatementTimeout("the read of a signed file ran past its limit")

    def record(self) -> dict:
        """What the file says about its reading: signed with it."""
        out: dict = {"library_as_of": self.at, "library_as_of_within_s": self.within_s, "one_state": self.one_state}
        if self.separately:
            out["read_separately"] = list(self.separately)
        return out


def as_of_words(library_read: dict | None) -> str | None:
    """The moment as a published text says it, or None when the reads were not of one state."""
    if not library_read or not library_read.get("one_state"):
        return None
    n = library_read["library_as_of_within_s"]
    return f"{library_read['library_as_of']} (to within {n} second{'' if n == 1 else 's'})"


@contextmanager
def signed_read(db: Session, *, mentions_view: bool = False) -> Iterator[SignedRead]:
    """Read the corpus as it is now, whatever is written meanwhile, for one signed or published file.

    ``db`` is the request's own session: its pooled connection goes back at once, and a read-only connection of its own
    serves the block (a session on another engine, as a test injects, is used as it is). A refusal, an error and the limit
    all release it; ``mentions_view`` makes the keyword view a dossier reads first, when it is missing (the snapshot cannot
    write). A second one while another runs is refused (429). Past :func:`read_limit_s`, or when memory runs short, the answer is a 503 and nothing is signed."""
    from src.api import export_slots
    from src.database.read_snapshot import read_snapshot_session
    from src.database.session import engine as main_engine

    slot = None
    try:
        bind = db.get_bind()
        own = bind is main_engine and getattr(bind.dialect, "name", "") == "sqlite"
        if own and mentions_view:
            from src.database.derived_views import require_mentions_view

            require_mentions_view(db)  # before the slot: making the view can wait for a writer
        slot = export_slots.claim(export_slots.SIGNED_READ, busy=ANOTHER_READ)
        if own:
            db.close()
            with read_snapshot_session() as snap:
                yield from _reading(snap, one_state=True)
        else:
            yield from _reading(db, one_state=False)
    except StatementTimeout as exc:
        raise _scope_deadline_refusal(exc, READ_TIMEOUT) from exc
    finally:
        if slot is not None:
            slot.release()


def _reading(session: Session, *, one_state: bool) -> Iterator[SignedRead]:
    with statement_deadline(session, seconds=read_limit_s()):
        # the snapshot begins at the first read of the file, not at BEGIN, so one is made here, between two looks at the clock
        before = datetime.now(UTC)
        if one_state:
            session.execute(text("SELECT count(*) FROM sqlite_master")).scalar()
        after = datetime.now(UTC)
        # "at" is cut to whole seconds, up to one second early: on a clock that was set back meanwhile that adds up
        gap = (after - before).total_seconds()
        within = max(1, math.ceil(abs(gap)) + (1 if gap < 0 else 0))
        yield SignedRead(db=session, at=after.isoformat(timespec="seconds"), within_s=within, one_state=one_state)
