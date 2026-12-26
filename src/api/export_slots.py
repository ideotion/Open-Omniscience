"""One diagnostics export of each kind at a time, and a reader that stops reading lets go (row 798).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Nothing bounded how many source-quality or keyword exports ran at once. Each holds a database session (the source-quality
zip on the shared pool, for as long as it streams) and the memory of a whole-corpus pass, and a download that a local page
starts and then stops reading never ends by itself: about twelve took the small profile's whole pool (6 + 6), and every
other route then waited out the pool's 30 s time-out.

Rules, all per process (two servers on one data folder each keep their own, as the backup slot does):

* A KIND holds one slot (:data:`KINDS`). A second request of a kind whose slot is held is refused at once with a 429,
  BEFORE it takes a database session: the slot is a dependency listed ahead of the session's. The refusal's words are
  :data:`src.api.heavy.BUSY_DETAIL` (no new sentence).
* ``Retry-After`` is sent only when this process has MEASURED an export like the running one: same kind and the same
  parameters that drive its cost (:data:`_COST_PARAMS`), and one whose maker RAN TO ITS END (:meth:`ExportSlot.ran_to_end`,
  called by the maker after its last piece; never on a disconnect, a stall, a stop or an error). The figure is that run's
  duration less what the running one has taken, at least 1 s: an estimate inferred from one measurement, not a promise.
  With nothing measured there is no header, because the time an export takes follows the corpus and the drive, which a
  refusing request cannot know (the 2026-10-17 lesson: a figure or none, never a guess).
* A slot is freed when the exchange ends, however it ends: the dependency's ``finally`` runs after the response has been
  sent, on an error, on a disconnect and on a stall. A maker still running a piece in the threadpool when the exchange
  ends keeps the slot through its own hold (:meth:`ExportSlot.hold`) until it has stopped, so a new export never starts
  beside one that is still reading.
* A STALL is a reader that keeps the connection open and reads nothing: the server's ``send`` then waits for room in the
  socket for ever. :class:`StallGuarded` gives each ``send`` of an export response :func:`stall_after_s` seconds. Past
  that the response ends and the answer is CUT, visibly: :class:`ExportCutLayer`, a layer outside the app's http
  middlewares, never passes on the end of the body, and times its own sends the same way, so the server closes the
  connection without the final chunk ("returned without completing response", a fixed line in its log, no path). A
  reader that comes back sees a download that failed, never a truncated file that ends like a whole one. (The http
  middlewares end a body cleanly when the route below them stops, which is why the cut is made outside them.)

No network, no database access of its own, no score.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import anyio
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from src.api.ended_task import end
from src.api.heavy import BUSY_DETAIL
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

SOURCE_QUALITY = "source-quality"
KEYWORDS = "keywords"
ARTICLES = "articles"
#: Row 1525: the evidence review and file, the methods appendix, a dossier file and the claim trail, one at a time between them:
#: each holds a read snapshot (``src.reporting.signed_read``), which keeps the write-ahead log from being emptied. Claimed there
#: (:func:`claim`), not as a dependency, so it is held exactly as long as the snapshot; never measured, so no ``Retry-After``.
SIGNED_READ = "signed-read"
#: The kinds, each with one slot: ``/api/diagnostics/source-quality``, ``/api/diagnostics/keywords`` (every format) and ``/api/articles/export`` (row 1337: it reads every
#: matching row, and sixty at once took a server to 3 to 4 GiB).
KINDS = (SOURCE_QUALITY, KEYWORDS, ARTICLES, SIGNED_READ)

#: The query parameters that change what an export of a kind costs: a measurement stands only for an export asked with
#: the same ones (a 9 MB digest says nothing about every keyword of the corpus).
_COST_PARAMS: dict[str, tuple[str, ...]] = {
    SOURCE_QUALITY: (),
    KEYWORDS: ("format", "digest", "per_lang", "page", "max_mb"),
    ARTICLES: (),  # what it costs follows the whole filter, so nothing is measured and no Retry-After is sent
    SIGNED_READ: (),
}

_LOCK = threading.Lock()
_HELD: dict[str, ExportSlot] = {}
#: (kind, variant) -> seconds the last export asked that way took, among those whose maker ran to its end.
_LAST_RUN_S: dict[tuple[str, str], float] = {}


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

    def __init__(self, kind: str, variant: str = "") -> None:
        self.kind = kind
        self.variant = variant
        self.started = time.monotonic()
        self._holds = 1
        self._measured = False
        self.release = _once(self._drop)  # the claiming request's own hold

    def hold(self) -> Callable[[], None]:
        """Another hold on this slot (the maker of a streamed answer); the callable returned releases it, once."""
        with _LOCK:
            self._holds += 1
        return _once(self._drop)

    def ran_to_end(self) -> None:
        """The maker made the whole export: its duration is what the next refusal's ``Retry-After`` is built from.
        Called only by a maker that finished; a disconnect, a stall, a stop or an error never calls it."""
        with _LOCK:
            if self._measured:
                return
            self._measured = True
            _LAST_RUN_S[(self.kind, self.variant)] = time.monotonic() - self.started

    def _drop(self) -> None:
        with _LOCK:
            self._holds -= 1
            if self._holds > 0:
                return
            if _HELD.get(self.kind) is self:
                del _HELD[self.kind]


def ran_to_end(slot: object) -> None:
    """:meth:`ExportSlot.ran_to_end` when ``slot`` is one (a direct call of a route passes none)."""
    if isinstance(slot, ExportSlot):
        slot.ran_to_end()


def _retry_after_s(running: ExportSlot) -> int | None:
    """The measured estimate of the running export's remaining time, or None when nothing like it was measured."""
    last = _LAST_RUN_S.get((running.kind, running.variant))
    if last is None:
        return None
    return max(1, math.ceil(last - (time.monotonic() - running.started)))


def claim(kind: str, variant: str = "", *, busy: str = BUSY_DETAIL) -> ExportSlot:
    """Take ``kind``'s slot, or raise the 429 saying ``busy`` (with ``Retry-After`` when measured) if another export of it holds it."""
    with _LOCK:
        running = _HELD.get(kind)
        if running is None:
            slot = ExportSlot(kind, variant)
            _HELD[kind] = slot
            return slot
        wait = _retry_after_s(running)
    headers = {} if wait is None else {"Retry-After": str(wait)}
    raise HTTPException(status_code=429, detail=busy, headers=headers)


def _variant(kind: str, request: Request) -> str:
    q = request.query_params
    return "&".join(f"{name}={q.get(name, '')}" for name in _COST_PARAMS[kind])


def export_slot(kind: str) -> Callable[..., AsyncIterator[ExportSlot]]:
    """The FastAPI dependency holding ``kind``'s slot for the whole exchange. List it BEFORE the session's dependency, so a
    refused request never takes a connection. Async, so neither the claim nor the release waits for a threadpool thread."""
    if kind not in KINDS:
        raise ValueError(f"unknown export kind {kind!r}")

    async def _slot(request: Request) -> AsyncIterator[ExportSlot]:
        slot = claim(kind, _variant(kind, request))
        try:
            yield slot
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

#: The scope key :class:`ExportCutLayer` puts its state under for the layers below it: ``export`` (an export response
#: has started) and ``cut`` (it was ended by a stall).
CUT_STATE = "oo.export_cut"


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
    """Put before a Starlette response class: every ``send`` of the response is timed (:func:`stall_guarded`). A stall
    ends the response and marks the exchange CUT for :class:`ExportCutLayer`, which keeps the end of the body from the
    reader; whatever the exchange holds (its slot, its session) is released by the code that runs when it ends."""

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        state = scope.get(CUT_STATE)
        if isinstance(state, dict):
            state["export"] = True
        try:
            await super().__call__(scope, receive, stall_guarded(send, stall_after_s()))  # type: ignore[misc]
        except ExportStalled:
            if isinstance(state, dict):
                state["cut"] = True
            _LOG.info("export response cut: a send waited more than %g s for the reader", stall_after_s())


class MadeInPieces(StallGuarded, StreamingResponse):
    """A file made while it is sent (row 1356): ``pieces`` runs in the threadpool, one piece per call, and ``release`` (the session, the maker's hold on
    the slot) is called once when it has stopped, however it ends. The first piece is made here, so what goes wrong before the answer starts is raised to
    the route. After that the status has gone out: a failure marks the exchange CUT, as a stall does, so the reader gets a download that failed and never a
    shorter file that looks whole."""

    def __init__(self, pieces: Iterator[bytes], reader: Reader, release: Callable[[], None], *, media_type: str, headers: dict[str, str] | None = None) -> None:
        self._release = _once(release)
        self._reader = reader
        self._failed = False
        try:
            self._maker = self._run(next(pieces, b""), pieces)
            super().__init__(self._maker, media_type=media_type, headers=headers)
        except BaseException:
            pieces.close()  # type: ignore[attr-defined]
            self._release()
            raise

    def _run(self, first: bytes, pieces: Iterator[bytes]) -> Iterator[bytes]:
        try:
            yield first
            yield from pieces
        except Exception as exc:  # noqa: BLE001 - the exchange cuts the answer
            self._failed = True
            if not self._reader.gone():  # else nobody is there, and it is not an error of the app
                log_failure(_LOG, "article export cut: it failed after it had started", exc)
        finally:
            pieces.close()  # type: ignore[attr-defined]
            self._release()

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        state = scope.get(CUT_STATE)

        async def _send(message: dict) -> None:
            # Looked at before the end of the body goes out: this response then never sends it, and the layer keeps back the one a middleware makes up.
            if self._failed and message.get("type") == "http.response.body" and not message.get("more_body", False):
                if isinstance(state, dict):
                    state["cut"] = True
                return
            await send(message)

        try:
            await super().__call__(scope, receive, _send)
        finally:
            self._reader.leave()
            # ValueError: a piece is still being made in the threadpool; it ends at its next look at the reader, and releases itself then.
            # Closing a maker that never started runs no ``finally``, so it is released here too.
            with contextlib.suppress(ValueError):
                self._maker.close()  # type: ignore[attr-defined]
                self._release()


class _Cut(Exception):
    """Raised by :class:`ExportCutLayer`'s send to stop the layers below it from finishing a cut answer."""


class ExportCutLayer:
    """A pure ASGI layer outside the app's http middlewares (registered after them): it makes a stalled export's end
    VISIBLE. When the response below it was cut (:class:`StallGuarded` set ``cut``), the end of the body is never passed
    on; and for an export response, its own sends are timed too, since a middleware below can hold the last piece on a
    stalled socket. Either way it returns without completing the response and the server closes the connection. Every
    other request passes through untouched (a dict in the scope and one check per send)."""

    def __init__(self, inner) -> None:  # noqa: ANN001
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope.get("type") != "http":
            await self.inner(scope, receive, send)
            return
        state: dict = {"export": False, "cut": False}
        scope[CUT_STATE] = state

        async def guarded(message: dict) -> None:
            if not state["export"]:
                await send(message)
                return
            if state["cut"] and message.get("type") == "http.response.body" and not message.get("more_body", False):
                raise _Cut
            try:
                await stall_guarded(send, stall_after_s())(message)
            except ExportStalled:
                state["cut"] = True
                raise _Cut from None

        try:
            await self.inner(scope, receive, guarded)
        except* _Cut:  # a cut, alone or in a task group's group; anything else goes on as it was raised
            _LOG.info("export response cut: the connection is closed without the end of the body")


# --------------------------------------------------------------------------- #
# A reader that has gone (row 1337)
# --------------------------------------------------------------------------- #

#: Once the reader has gone: how often the statement running for them is interrupted again, in seconds, until the export has ended.
_GONE_POLL_S = 0.25


class ReaderGone(Exception):
    """The reader closed the connection while the export was being made."""


class Reader:
    """Whether the reader of the export being made is still connected. A plain ``def`` route is never told, and used to build the whole file for nobody."""

    def __init__(self) -> None:
        self._gone = threading.Event()
        self._over = False
        self._raw: Any = None

    def reads_from(self, raw: Any) -> None:
        """``raw``: the driver connection whose statement is interrupted once the reader has gone."""
        self._raw = raw

    def gone(self) -> bool:
        return self._gone.is_set()

    def leave(self) -> None:
        """The exchange is over: whatever is still being made for it is for nobody."""
        self._gone.set()

    def check(self) -> None:
        """:class:`ReaderGone` once the reader has left."""
        if self._gone.is_set():
            raise ReaderGone

    def ends(self) -> None:
        """The exchange is over: the watch stops at its next look, whatever becomes of its cancel."""
        self._raw, self._over = None, True

    async def _watch(self, request: Request) -> None:
        while not self._over:
            if not self._gone.is_set():
                # Waiting for it, not polling: ``is_disconnected`` cancels its own read, and under the app's http middlewares that loses the message.
                if (await request.receive()).get("type") == "http.disconnect":
                    self._gone.set()
                continue
            if self._raw is not None:
                # At every look, not once: the next statement of the same export is ended too. With none running it does nothing.
                with contextlib.suppress(Exception):
                    self._raw.interrupt()
            await anyio.sleep(_GONE_POLL_S)


async def export_reader(request: Request) -> AsyncIterator[Reader]:
    """The FastAPI dependency: a :class:`Reader` watched for as long as the route's function runs and its answer is sent."""
    reader = Reader()
    task = asyncio.create_task(reader._watch(request))
    try:
        yield reader
    except Exception as exc:
        # The route's own error, or the interrupted statement's: nobody is there to read it, so it is neither an app error nor a file.
        if reader.gone():
            raise HTTPException(status_code=499, detail="The reader closed the connection.") from exc
        raise
    finally:
        reader.ends()
        await end(task)  # not one cancel: it can be swallowed, and the answer then waited for this for ever
