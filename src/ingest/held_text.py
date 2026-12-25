"""Is this text already stored? The question every ingest path asks of ``articles.hash`` (row 1313, R1149, R1151).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The column is UNIQUE, and a row restored by an older version can hold one text under another text's hash. Then the hash alone
says "already stored" of a text that is not here. So a hit is believed only when the held row's own text gives that hash
(:func:`held_article_id`); otherwise the writer frees the hash first (:func:`release_hash`) and stores its text.
"""

from __future__ import annotations

import logging
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import LargeBinary, cast, event, inspect, select, text, update
from sqlalchemy.orm import Session

from src.database.models import Article
from src.database.writer import hold_write_window, holds_write_window, release_if_held
from src.monitoring.secret_scrub import log_failure
from src.utils import article_hash as ah

_LOG = logging.getLogger(__name__)

#: The re-keyed rows of a session's open transaction, for the custody entries written once it has ended. Weak: it ends with the session.
_REKEYED: WeakKeyDictionary[Session, list[tuple[int, str, str, str]]] = WeakKeyDictionary()


def _held(session: Session, content_hash: str) -> tuple[int, ah.Body, str] | None:
    """The row stored under ``content_hash``: its id, its text and what its hash is worth (:func:`ah.judge`). Read as BYTES: a
    text an old restore left undecodable is a hash that is not good, never an error that stops a whole collection or import."""
    row = session.execute(
        select(Article.id, Article.hash, cast(Article.url, LargeBinary), cast(Article.content, LargeBinary),
               cast(Article.compressed_content, LargeBinary), cast(Article.quarantine_reason, LargeBinary))
        .where(Article.hash == content_hash)
    ).first()
    if row is None:
        return None
    body = ah.row_body(row[3], row[4])
    reason = row[5].decode("utf-8", "replace") if row[5] is not None else None
    return int(row[0]), body, ah.judge(row[1], body, row[2], reason)


def held_article_id(session: Session, content_hash: str) -> int | None:
    """The article stored under ``content_hash`` whose text it is, or ``None``. Reads only. A row whose text cannot be read here
    counts as holding it, as before: nothing shows that it does not."""
    held = _held(session, content_hash)
    return held[0] if held is not None and held[2] != "bad" else None


def _to_free(held: tuple[int, ah.Body, str], content_hash: str, hazard: bool) -> bool:
    return held[2] == "bad" or (hazard and held[2] == "good" and ah.reads_as_hazard(held[1])
                                     and ah.text_hash(held[1].text) == content_hash)  # never an event's own row


def release_hash(session: Session, content_hash: str, *, hazard: bool = False) -> bool:
    """Before a text is stored: if its hash is held by a row whose text it is not, give that row its neutral key. The text of
    the row is never touched, nor its date of change. Not committed: it lands or rolls back with the caller's own write. ``hazard``: the text is a
    hazard event's, so a row whose text only begins with an event's address gives the hash up too (:func:`ah.reads_as_hazard`)."""
    with session.no_autoflush:
        held = _held(session, content_hash)
        if held is None or not _to_free(held, content_hash, hazard):
            return False
        # Read again with the write window held: another writer may have given the row its true text since.
        had_window = holds_write_window(session)
        hold_write_window(session)
        held = _held(session, content_hash)
        if held is None or not _to_free(held, content_hash, hazard):
            if not had_window:  # nothing was written: the caller may go on without a commit, and must not keep others waiting
                release_if_held(session)
            return False
        article_id, body, _ = held
        claim = ah.claimed_text(content_hash)
        taken = {h for (h,) in session.execute(select(Article.hash).where(Article.hash.in_(ah.neutral_keys(body.identity, claim))))}
        key = next((k for k in ah.neutral_keys(body.identity, claim) if k not in taken), None) or ah.spare_key()
        session.execute(
            update(Article).where(Article.id == article_id)
            .values(hash=key, content_multihash=claim, updated_at=Article.updated_at)
            .execution_options(synchronize_session=False)  # the loaded object is expired below
        )
        if _has_alternates(session):  # a kept alternate names its article by the hash, so it follows the row
            session.execute(
                text("UPDATE metadata_alternates SET identity = json_set(identity, '$.article_hash', :key)"
                     " WHERE CASE WHEN json_valid(identity) THEN json_extract(identity, '$.article_hash') END = :old"),
                {"key": key, "old": content_hash},
            )
        loaded = session.identity_map.get(inspect(Article).identity_key_from_primary_key((article_id,)))
        if loaded is not None:
            session.expire(loaded, ["hash", "content_multihash"])
    if session not in _REKEYED:
        _REKEYED[session] = []
        event.listen(session, "after_transaction_end", _log_when_ended)
    _REKEYED[session].append((article_id, ah.text_hash(body.text), claim[len(ah.CLAIMED_PREFIX):], key))
    return True


def _has_alternates(session: Session) -> bool:
    return session.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metadata_alternates'")).first() is not None


def _log_when_ended(session: Session, transaction: Any) -> None:
    """The custody entries, once the OUTERMOST transaction is over (a savepoint also "commits") and the writer's gate is free.
    What was committed is read back from the store: a row rolled back, in whole or by a savepoint, or given its true text in the
    same transaction (its hash is then good again) holds no neutral key, so nothing is signed about it."""
    if transaction.parent is not None or not _REKEYED.get(session):
        return
    rows, _REKEYED[session] = _REKEYED[session], []
    try:
        ids = [r[0] for r in rows]
        with session.get_bind(Article).engine.connect() as con:
            now: dict[int, str] = {}
            for i in range(0, len(ids), 500):
                now.update({int(a): h for a, h in con.execute(
                    select(Article.id, Article.hash).where(Article.id.in_(ids[i:i + 500])))})
        done = [r for r in dict.fromkeys(rows) if now.get(r[0]) == r[3]]
        if done:
            from src.custody.rekeys import record_articles

            record_articles(done)
    except Exception as exc:  # noqa: BLE001 - the caller's write is already committed; custody is auxiliary
        log_failure(_LOG, "custody: re-keyed articles were not logged", exc, level=logging.WARNING)
