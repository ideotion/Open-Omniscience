"""One class-level ``engine_disposed`` listener, registered before any engine exists, that calls the callbacks other modules add.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 469 (the pattern row 468 found): SQLAlchemy keeps an engine's listeners in a deque and walks it with no lock, so an
``event.listen`` onto an engine another thread is using can raise "deque mutated during iteration" in that thread. A module that
wants to hear about a dispose at runtime adds a callback HERE instead, to a list this module guards with its own lock; the one
SQLAlchemy registration happens when :mod:`src.database.session` imports this module, before it builds an engine.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine

_LOG = logging.getLogger(__name__)
_LOCK = threading.Lock()
_CALLBACKS: list[Callable[[Any], None]] = []


def on_engine_disposed(callback: Callable[[Any], None]) -> None:
    """Call ``callback(engine)`` after every ``Engine.dispose()`` from now on. Idempotent; safe at any time, from any thread."""
    with _LOCK:
        if callback not in _CALLBACKS:
            _CALLBACKS.append(callback)


def _dispatch(engine) -> None:
    with _LOCK:
        callbacks = list(_CALLBACKS)
    for callback in callbacks:
        try:
            callback(engine)
        except Exception as exc:  # noqa: BLE001 - one callback's failure must not stop a dispose or the others
            _LOG.debug("engine_disposed callback failed: %s", type(exc).__name__)


if not event.contains(Engine, "engine_disposed", _dispatch):
    event.listen(Engine, "engine_disposed", _dispatch)
