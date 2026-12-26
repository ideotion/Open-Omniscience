"""The answers of the five heaviest pages, kept from Home's last refresh, with their date (row 1535).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. The buried topics, the flooded topics, the manufactured emergence, the story propagation and the map's top words each read
weeks of mentions. On a large library that takes longer than a page may (60 s), so the page showed nothing. Home's refresh after
a collection pass needs four of them for its cards anyway: it now reads the weeks ONCE (``window_pass``), answers all five, and
the answers stay here for the pages.

WHAT IS SERVED. Only what a page asks with its own defaults, only when the reading was slow (:data:`WORTH_KEEPING_S`: a small
library's pages read for themselves and are always current), and only while it is true to the library: a deletion, a quarantine, a
restore or a re-index raises the corpus epoch, a changed keyword filter changes its fingerprint, and either makes every kept answer
void at once. New articles do not: the answer says when it was computed, and the page shows that. Past :data:`KEPT_FOR_S` the pages
read live again.

WHERE. In this process's memory and nowhere else: no table, no file, nothing for a backup, an export or a wipe to look after. After a
start the pages read live until Home's first refresh. A library that is closed, wiped or replaced takes them with it (:func:`forget`).
"""

from __future__ import annotations

import copy
import inspect
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from src.analytics.window_pass import Stopped, Tallies, read_window
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: A reading faster than this is not worth an older answer: about what a page may take before a reader wonders.
WORTH_KEEPING_S = 5.0
#: How long a kept answer may be shown: a day's collection, and the night after it.
KEPT_FOR_S = 36 * 3600.0
#: The most items any of these pages asks for; a page that asks for fewer gets the first ones.
MOST_ITEMS = 100


@dataclass(frozen=True)
class _Kept:
    library: Any  # the engine itself: an id could be given again to another
    corpus: tuple[str, ...]
    filters: str
    asked: dict[str, dict[str, Any]]
    answers: dict[str, dict[str, Any]]
    computed_at: datetime
    since: float
    took_s: float

    def is_fresh(self) -> bool:
        """By both clocks: the first stands still while a computer sleeps, the second can be set back."""
        return time.monotonic() - self.since <= KEPT_FOR_S and (datetime.now(UTC) - self.computed_at).total_seconds() <= KEPT_FOR_S


_kept: _Kept | None = None
_refreshing = threading.Lock()
_keeping = threading.Lock()
#: Moved by :func:`forget`: a refresh that began before it keeps nothing.
_era = 0
#: Set while Home's cards are made right after a refresh: they take its answers whatever the library's size.
_making_cards: ContextVar[bool] = ContextVar("oo_kept_answers_for_cards", default=False)


@contextmanager
def for_the_cards() -> Iterator[None]:
    token = _making_cards.set(True)
    try:
        yield
    finally:
        _making_cards.reset(token)


def _own_settings() -> dict[str, dict[str, Any]]:
    """What a page is asked beside its function's own defaults: the operator's settings for Home's flooded-topic card."""
    from src.briefing.catalog import settings_for

    flood = settings_for("flooded_topic")
    return {"flood": {k: flood[k] for k in ("recent_days", "baseline_days", "min_recent_articles", "min_share", "z_min")}}


def _finders() -> dict[str, Callable[..., dict[str, Any]]]:
    from src.analytics.concentration import find_buried_topics, find_flooded_topics
    from src.analytics.emergence import find_manufactured_emergence
    from src.analytics.queries import map_data
    from src.analytics.story_propagation import find_story_propagation

    return {"bury": find_buried_topics, "flood": find_flooded_topics, "emergence": find_manufactured_emergence,
            "propagation": find_story_propagation, "map": map_data}


def _question(name: str, asked: dict[str, Any]) -> dict[str, Any]:
    """The whole question, every default filled in, so that one asked in part is compared in full."""
    known = inspect.signature(_finders()[name]).parameters
    return {k: asked.get(k, p.default) for k, p in known.items() if k not in ("session", "tallies", "max_items", "budget_s")} | asked


def _state(session: Session) -> tuple[Any, tuple[str, ...], str]:
    """The library, its epoch with the source deletions still open, and the word filters. Raises when one cannot be read: nothing is
    kept or shown then."""
    from src.analytics.corpus_epoch import CORPUS_EPOCH_KEY
    from src.analytics.filters import settings_fingerprint
    from src.database.models import DerivedMeta
    from src.database.segment_delete import INTENT_PREFIX

    # The columns, never ``session.get``: its identity map would hide another connection's change. A source whose deletion has begun leaves
    # every live read at once, before the epoch moves.
    rows = session.query(DerivedMeta.key, DerivedMeta.value).filter(
        or_(DerivedMeta.key == CORPUS_EPOCH_KEY, DerivedMeta.key.startswith(INTENT_PREFIX, autoescape=True)))
    corpus = tuple(sorted(f"{key}={value}" if key == CORPUS_EPOCH_KEY else str(key) for key, value in rows))
    return session.get_bind(), corpus, settings_fingerprint()


def refresh(session: Session, *, should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Read the weeks once and answer the five pages. What was kept before stays until the new answers are whole, and when they
    never are (stopped, failed, or the library changed meanwhile)."""
    global _kept
    if not _refreshing.acquire(blocking=False):
        return {"kept": False, "why": "another refresh is running"}
    began, era = time.monotonic(), _era
    computed_at = datetime.now(UTC)
    try:
        state = _state(session)
        own = _own_settings()
        asked = {name: _question(name, own.get(name, {})) for name in _finders()}
        tallies = read_window(session, should_stop=should_stop)
        answers = {name: _answer(session, name, find, own.get(name, {}), tallies, should_stop) for name, find in _finders().items()}
        if _state(session) != state:
            return {"kept": False, "why": "the library or the word filters changed meanwhile"}
        took = time.monotonic() - began
        new = _Kept(*state, asked, {n: a for n, a in answers.items() if a is not None}, computed_at, began, took)
        with _keeping:
            if era != _era:
                return {"kept": False, "why": "the library was closed or replaced meanwhile"}
            _kept = new
        return {"kept": True, "seconds": round(took, 1), "mentions": tallies.rows}
    except Stopped:
        return {"kept": False, "why": "stopped"}
    except Exception as exc:  # noqa: BLE001 - the pages and the cards read for themselves, as they did before
        log_failure(_LOG, "the pages' shared reading failed; each page reads for itself", exc, level=logging.WARNING)
        return {"kept": False, "why": "failed"}
    finally:
        _refreshing.release()


def _answer(
    session: Session, name: str, find: Callable[..., dict[str, Any]], asked: dict[str, Any], tallies: Tallies,
    should_stop: Callable[[], bool] | None,
) -> dict[str, Any] | None:
    if should_stop is not None and should_stop():
        raise Stopped("the refresh was stopped")
    if name == "map":
        from src.analytics.queries import map_needs_the_live_read

        if map_needs_the_live_read(tallies):
            return None
    more = {} if name == "map" else {"max_items": MOST_ITEMS}
    if asked.get("recent_days", tallies.windows.recent_days) != tallies.windows.recent_days:
        return None  # the operator's own window for this card: it reads for itself
    return find(session, **asked, **more, tallies=tallies)


def for_a_card(session: Session, name: str, *, items: int, **asked: Any) -> dict[str, Any] | None:
    """The answer of the refresh this card is made in, or ``None``: made any other way, a card reads for itself."""
    return _answered(session, name, items, asked) if _making_cards.get() else None


def answer(session: Session, name: str, *, items: int | None = None, **asked: Any) -> dict[str, Any] | None:
    """The kept answer to exactly this question, with ``computed_at`` and ``kept``, or ``None``: the page then reads live."""
    kept = _kept
    if kept is None or kept.took_s < WORTH_KEEPING_S or not kept.is_fresh():
        return None
    return _answered(session, name, items, asked)


def _answered(session: Session, name: str, items: int | None, asked: dict[str, Any]) -> dict[str, Any] | None:
    kept = _kept
    if kept is None or name not in kept.answers or (items or 0) > MOST_ITEMS:
        return None
    if _question(name, asked) != kept.asked[name]:
        return None
    try:
        if _state(session) != (kept.library, kept.corpus, kept.filters):
            return None
    except Exception as exc:  # noqa: BLE001 - what cannot be checked is not shown; the caller reads live
        log_failure(_LOG, "could not check the kept answers against the library", exc, level=logging.WARNING)
        return None
    out = copy.deepcopy(kept.answers[name])
    if items is not None:
        out["items"] = out["items"][:items]
        out["count"] = len(out["items"])
    out["kept"] = True
    out["computed_at"] = kept.computed_at.isoformat(timespec="seconds")
    return out


def forget() -> None:
    """The library is closed, wiped or replaced by another file: nothing read before this is shown or stays in memory after it."""
    global _kept, _era
    with _keeping:
        _era += 1
        _kept = None
