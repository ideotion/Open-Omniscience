"""One diagnostics export of each kind at a time, and a reader that stops reading lets go (row 798).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Nothing bounded how many source-quality or keyword exports ran at once. Each holds a database session (the source-quality
zip on the shared pool, for as long as it streams) and the memory of a whole-corpus pass, and a download that a local page
starts and then stops reading never ends by itself: about twelve took the small profile's whole pool (6 + 6), and every
other route then waited out the pool's 30 s time-out.

Two rules, both per process (two servers on one data folder each keep their own, as the backup slot does):

* A KIND holds one slot (:data:`KINDS`). A second request of a kind whose slot is held is refused at once with a 429,
  BEFORE it takes a database session: the slot is a dependency listed ahead of the session's. The refusal's words are
  :data:`src.api.heavy.BUSY_DETAIL` (no new sentence). It carries ``Retry-After`` only when this process has measured an
  export of that kind: what the last one that ended without an error took, less what the running one has taken, at
  least 1 s. That is an estimate inferred from one measurement, not a promise; with nothing measured there is no
  header, because the time an export takes follows the corpus and the drive, which a refusing request cannot know (the
  2026-10-17 lesson: a figure or none, never a guess).
* A slot is freed when the exchange ends, however it ends: the dependency's ``finally`` runs after the response has been
  sent, on an error, on a disconnect and on a stall. A STALL is a reader that keeps the connection open and reads
  nothing: the server's ``send`` then waits for room in the socket for ever. :class:`StallGuarded` gives each ``send``
  of an export response :func:`stall_after_s` seconds; past that the response ends (the server closes the connection)
  and the slot is freed with it. A maker still running a piece in the threadpool when the exchange ends keeps the slot
  through its own hold (:meth:`ExportSlot.hold`) until it has stopped, so a new export never starts beside one that is
  still reading.

No network, no database access of its own, no score.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
from fastapi import HTTPException

from src.api.heavy import BUSY_DETAIL

_LOG = logging.getLogger(__name__)

SOURCE_QUALITY = "source-quality"
KEYWORDS = "keywords"
#: The kinds, each with one slot: ``/api/diagnostics/source-quality`` and ``/api/diagnostics/keywords`` (every format).
KINDS = (SOURCE_QUALITY, KEYWORDS)

_LOCK = threading.Lock()
_HELD: dict[str, ExportSlot] = {}
#: Seconds the last export of a kind took, among those that ended without an error (this process's clock).
_LAST_RUN_S: dict[str, float] = {}


def _once(fn: Callable[[], None]) -> Callable[[], None]:
    """``fn`` callable any number of times, run the first time only (a release reached by two paths frees once)."""
    done = threading.Event()
    guard = threading.Lock()

    def call() -> None:
        with guard:
            if done.is_set():
                return
            done.set()
        fn()

    return call


class ExportSlot:
    """A kind's slot, held by the request that claimed it and by any hold taken from it; freed when every one is released."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.started = time.monotonic()
        self._holds = 1
        self._ok = False
        self.release = _once(self._drop)  # the claiming request's own hold

    def hold(self) -> Callable[[], None]:
        """Another hold on this slot (the maker of a streamed answer); the callable returned releases it, once."""
        with _LOCK:
            self._holds += 1
        return _once(self._drop)

    def ended_well(self) -> None:
        """The exchange ended without an error: its duration may stand for the next refusal's ``Retry-After``."""
        self._ok = True

    def _drop(self) -> None:
        with _LOCK:
            self._holds -= 1
            if self._holds > 0:
                return
            if _HELD.get(self.kind) is self:
                del _HELD[self.kind]
            if self._ok:
                _LAST_RUN_S[self.kind] = time.monotonic() - self.started


def _retry_after_s(kind: str, running: ExportSlot) -> int | None:
    """The measured estimate of the running export's remaining time, or None when nothing of this kind was measured."""
    last = _LAST_RUN_S.get(kind)
    if last is None:
        return None
    return max(1, math.ceil(last - (time.monotonic() - running.started)))


def claim(kind: str) -> ExportSlot:
    """Take ``kind``'s slot, or raise the 429 (with ``Retry-After`` when measured) if another export of it holds it."""
    with _LOCK:
        running = _HELD.get(kind)
        if running is None:
            slot = ExportSlot(kind)
            _HELD[kind] = slot
            return slot
        wait = _retry_after_s(kind, running)
    headers = {} if wait is None else {"Retry-After": str(wait)}
    raise HTTPException(status_code=429, detail=BUSY_DETAIL, headers=headers)


def export_slot(kind: str) -> Callable[[], AsyncIterator[ExportSlot]]:
    """The FastAPI dependency holding ``kind``'s slot for the whole exchange. List it BEFORE the session's dependency, so a
    refused request never takes a connection. Async, so neither the claim nor the release waits for a threadpool thread."""
    if kind not in KINDS:
        raise ValueError(f"unknown export kind {kind!r}")

    async def _slot() -> AsyncIterator[ExportSlot]:
        slot = claim(kind)
        try:
            yield slot
            slot.ended_well()
        finally:
            slot.release()

    return _slot


def held(kind: str) -> bool:
    """Whether ``kind``'s slot is held now (diagnostics and tests)."""
    with _LOCK:
        return kind in _HELD


def _reset_for_tests() -> None:
    with _LOCK:
        _HELD.clear()
        _LAST_RUN_S.clear()


# --------------------------------------------------------------------------- #
# A reader that stops reading
# --------------------------------------------------------------------------- #

class ExportStalled(Exception):
    """A ``send`` of an export response waited longer than :func:`stall_after_s`: the reader has stopped reading.

    Not an ``OSError`` on purpose: Starlette turns an ``OSError`` from a send into a ``ClientDisconnect``."""


def stall_after_s() -> float:
    """How long one ``send`` of an export response may wait for the reader (``OO_EXPORT_STALL_S``, default 120 s; 0 = no
    limit). It times the wait for room in the socket, never the making of a piece, which can take minutes on a large
    corpus: a reader that is reading empties the socket in far less than this on a loopback connection."""
    try:
        return max(0.0, float(os.getenv("OO_EXPORT_STALL_S", "120")))
    except ValueError:
        return 120.0


def stall_guarded(send: Callable[[dict], Any], seconds: float) -> Callable[[dict], Any]:
    """``send`` that raises :class:`ExportStalled` when one message waits more than ``seconds`` (0: ``send`` itself)."""
    if seconds <= 0:
        return send

    async def _send(message: dict) -> None:
        try:
            with anyio.fail_after(seconds):
                await send(message)
        except TimeoutError:
            raise ExportStalled(f"a send waited more than {seconds:g} s for the reader") from None

    return _send


class StallGuarded:
    """Put before a Starlette response class: every ``send`` of the response is timed (:func:`stall_guarded`), and a stall
    ends the response quietly. The server then closes the connection, since the answer was never completed, and
    whatever the exchange holds (its slot, its session) is released by the code that runs when it ends."""

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        try:
            await super().__call__(scope, receive, stall_guarded(send, stall_after_s()))  # type: ignore[misc]
        except ExportStalled:
            _LOG.info("export response ended: a send waited more than %g s for the reader", stall_after_s())
