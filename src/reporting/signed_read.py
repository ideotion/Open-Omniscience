"""One reading moment for everything a signed or published file says about the library (row 1525).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A signed file is made from several reads: which articles match, then the articles themselves, a chunk at a time, then
(for the methods appendix) the articles once more. On an ordinary session each read sees the newest state, so an article
rewritten in between (the Wikipedia, law, hazard and statistics lanes rewrite theirs in place), or replaced under the same
id, was signed as a match although it no longer was one. Here every read of the corpus goes through one read-only snapshot
(:mod:`src.database.read_snapshot`), opened at the first read and released before the answer is sent, whatever happened.

The snapshot covers the corpus database only. A lane's own store (``wiki.db``, ``osm.db``) and cached files are other
files; what a file holds of them is named in it as read separately (:meth:`SignedRead.record`).
"""

from __future__ import annotations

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

_DEFAULT_LIMIT_S = 600.0


def read_limit_s() -> float:
    """The longest one file's read may hold its snapshot (``OO_EVIDENCE_READ_LIMIT_S``, default 600 s). Never off: the
    write-ahead log cannot be emptied while the snapshot is held, so a value that is not a positive number is the default."""
    try:
        value = float(os.environ.get("OO_EVIDENCE_READ_LIMIT_S", ""))
    except ValueError:
        return _DEFAULT_LIMIT_S
    return value if 0 < value <= 86_400 else _DEFAULT_LIMIT_S


@dataclass
class SignedRead:
    """The session every corpus read of one file goes through, and the moment it shows."""

    db: Session
    #: When the snapshot was taken (UTC, ISO 8601): the library as it was then is what the file holds.
    at: str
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
        out: dict = {"library_as_of": self.at, "one_state": self.one_state}
        if self.separately:
            out["read_separately"] = list(self.separately)
        return out


@contextmanager
def signed_read(db: Session, *, mentions_view: bool = False) -> Iterator[SignedRead]:
    """Read the corpus as it is now, whatever is written meanwhile, for one signed or published file.

    ``db`` is the request's own session: its pooled connection goes back at once, and a read-only connection of its own
    serves the block (a session on another engine, as a test injects, is used as it is). A refusal, an error and the limit
    all release it; ``mentions_view`` makes the keyword view a dossier reads first, when it is missing (the snapshot cannot
    write). Past :func:`read_limit_s`, or when memory runs short, the answer is a 503 and nothing is signed."""
    from src.database.read_snapshot import read_snapshot_session
    from src.database.session import engine as main_engine

    try:
        bind = db.get_bind()
        own = bind is main_engine and getattr(bind.dialect, "name", "") == "sqlite"
        if own:
            if mentions_view:
                from src.database.derived_views import require_mentions_view

                require_mentions_view(db)
            db.close()
            with read_snapshot_session() as snap:
                yield from _reading(snap, one_state=True)
        else:
            yield from _reading(db, one_state=False)
    except StatementTimeout as exc:
        raise _scope_deadline_refusal(exc, READ_TIMEOUT) from exc


def _reading(session: Session, *, one_state: bool) -> Iterator[SignedRead]:
    with statement_deadline(session, seconds=read_limit_s()):
        # the snapshot begins at the first read of the file, not at BEGIN, so one is made here, before the time is noted
        if one_state:
            session.execute(text("SELECT count(*) FROM sqlite_master")).scalar()
        yield SignedRead(db=session, at=datetime.now(UTC).isoformat(timespec="seconds"), one_state=one_state)
