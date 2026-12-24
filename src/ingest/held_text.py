"""Is this text already stored? The question every ingest path asks of ``articles.hash`` (row 1313, R1149, R1151).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The column is UNIQUE, and a row restored by an older version can hold one text under another text's hash. Then the hash alone
says "already stored" of a text that is not here. So a hit is believed only when the held row's own text gives that hash
(:func:`held_article_id`); otherwise the writer frees the hash first (:func:`release_hash`) and stores its text.
"""

from __future__ import annotations

from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from src.database.models import Article
from src.utils import article_hash as ah

#: The re-keyed rows of a session's open transaction, for the custody entry its commit writes. Weak: it ends with the session.
_UNCOMMITTED: WeakKeyDictionary[Session, list[tuple[int, str, str, str]]] = WeakKeyDictionary()


def _genuine(row: Any) -> bool:
    body = ah.stored_text(row.content, row.compressed_content)
    return ah.matching_kind(row.hash, body, row.url) is not None or ah.is_stand_in(row.hash, body, row.quarantine_reason)


def held_article_id(session: Session, content_hash: str) -> int | None:
    """The article stored under ``content_hash`` whose text it is, or ``None``. Reads only."""
    row = (
        session.query(Article.id, Article.hash, Article.url, Article.content, Article.compressed_content, Article.quarantine_reason)
        .filter(Article.hash == content_hash)
        .first()
    )
    return int(row.id) if row is not None and _genuine(row) else None


def release_hash(session: Session, content_hash: str) -> bool:
    """Before a text is stored: if its hash is held by a row whose text it is not, give that row its neutral key. The text of
    the row is never touched. Flushed, not committed: it lands or rolls back with the caller's own write."""
    with session.no_autoflush:
        art = session.query(Article).filter(Article.hash == content_hash).first()
        if art is None or art.hash != content_hash or _genuine(art):
            return False
        body = ah.stored_text(art.content, art.compressed_content)
        key = ah.free_key(body, lambda k: session.query(Article.id).filter(Article.hash == k).first() is not None)
    claimed = ah.claimed_text(content_hash)
    art.content_multihash = claimed
    art.hash = key
    if _has_alternates(session):  # a kept alternate names its article by the hash, so it follows the row
        session.execute(
            text("UPDATE metadata_alternates SET identity = json_set(identity, '$.article_hash', :key)"
                 " WHERE CASE WHEN json_valid(identity) THEN json_extract(identity, '$.article_hash') END = :old"),
            {"key": key, "old": content_hash},
        )
    session.flush()  # before the INSERT that takes the hash: one flush writes its INSERTs first
    if session not in _UNCOMMITTED:
        _UNCOMMITTED[session] = []
        event.listen(session, "after_commit", _log_committed)
        event.listen(session, "after_rollback", _forget)
    _UNCOMMITTED[session].append((int(art.id), ah.text_hash(body), claimed[len(ah.CLAIMED_PREFIX):], key))
    return True


def _has_alternates(session: Session) -> bool:
    return session.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'metadata_alternates'")).first() is not None


def _log_committed(session: Session) -> None:
    from src.custody.rekeys import record_article

    rows, _UNCOMMITTED[session] = _UNCOMMITTED.get(session) or [], []
    for row in rows:
        record_article(*row)


def _forget(session: Session) -> None:
    _UNCOMMITTED[session] = []
