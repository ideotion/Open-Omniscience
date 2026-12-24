"""The custody entries for articles given a neutral key (row 1313, R1151): the stored hash was not the text's hash.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Earlier entries name an article by its id and stay as they are; this one says which value the row held and which key it has now.
Written only where a custody log is kept (automatic logging on, or a log already on disk): a restore never starts one.
Best effort, as every automatic entry is: the re-keying is also in the restore report and on the row itself.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

_NOTE = ("the recorded hash was not a hash of the stored text under any formula this app has used; the text was not changed, "
         "the recorded value is kept as unchecked and the row has a neutral key")


def _kept() -> Any | None:
    """The custody settings when a log is kept here, else ``None``."""
    from src.custody.settings import load_settings
    from src.paths import data_dir

    prefs = load_settings()
    if prefs.store_unreadable or not (prefs.auto_log_on_ingest or (data_dir() / "custody_log.db").exists()):
        return None
    return prefs


def _record(entries: list[tuple[str, str, dict]]) -> int:
    from src.custody.log import CustodyAction, CustodyLog

    prefs = _kept()
    if prefs is None or not entries:
        return 0
    with CustodyLog() as log:
        for item_id, item_hash, metadata in entries:
            log.record(item_id, item_hash, CustodyAction.ANNOTATE, actor=prefs.default_actor or "ingest-pipeline",
                       metadata={"reason": "article hash replaced by a neutral key", "note": _NOTE, **metadata})
    return len(entries)


def rekey_digest(rows: list[tuple[int, str, str]]) -> str:
    """SHA-256 of every re-keyed row of a restore (article id, value held, new key), so one entry covers them all."""
    return hashlib.sha256(json.dumps([list(r) for r in rows], separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def record_restore(batch_ids: list[int]) -> int:
    """One entry per restored batch that re-keyed local articles, read from the batch's own report AFTER the swap made it live."""
    try:
        from sqlalchemy import bindparam, text

        from src.database.session import session_scope

        with session_scope() as s:
            rows = s.execute(text("SELECT id, report_json FROM merge_batches WHERE id IN :ids ORDER BY id")
                             .bindparams(bindparam("ids", expanding=True)), {"ids": list(batch_ids)}).fetchall()
        entries = []
        for batch, raw in rows:
            held = (json.loads(raw) if raw else {}).get("article_hashes") or {}
            if held.get("local_rekeyed"):
                entries.append((f"restore:{int(batch)}", str(held["rekeyed_digest"]), {
                    "count": held["local_rekeyed"], "articles": held.get("rekeyed") or [],
                    "item_hash_is": "SHA-256 of the JSON list of every [article id, value held, new key] in article order",
                }))
        return _record(entries)
    except Exception as exc:  # noqa: BLE001 - never undo or fail a committed restore
        log_failure(_LOG, "custody: the re-keyed articles of a restore were not logged", exc, level=logging.WARNING)
        return 0


def record_article(article_id: int, text_hash: str, was: str, key: str) -> None:
    """The entry for one article re-keyed because a fetch brought the text its hash really belongs to."""
    try:
        _record([(f"article:{int(article_id)}", text_hash, {"was": was, "key": key})])
    except Exception as exc:  # noqa: BLE001 - custody is auxiliary; never fail ingestion
        log_failure(_LOG, "custody: a re-keyed article was not logged", exc, level=logging.WARNING)
