"""
The controls a person presses in trouble never wait behind other requests (row 1337).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A plain ``def`` route runs on one of 40 threads that every request shares. With 40 slow reads under way, the airplane button, Stop, the power button and the emergency
wipe each waited for one of them to end: 25 to 73 seconds measured on a small library, during which the app could still fetch.

So those four routes are ``async``: what must happen at once (the kill switch's flag) is done on the event loop the moment the request has passed its checks, and what
takes time runs here, on threads no other route can take:

* :func:`in_order` -- one thread, for the network toggle and Stop: they start and stop the collector, so they run one after the other, in the order they arrived. An
  answer waits for that within a limit (:func:`within`, :func:`in_turn`): a collector that hangs holds up nothing but itself.
* :func:`at_once` -- a few threads, for what ends work under way. Nothing here waits for the collector.
* :func:`power_off` -- the power button's own.
* :func:`wipe` -- the emergency wipe's own, so nothing above can hold it up. A wipe still erasing when the app is closed is finished first (:func:`finish_wipes`).
* :func:`say_if_an_install_goes_on` -- the wait for a stopping AI install, which only the answer of an airplane press or a Stop is late for.

A job handed over always runs, also when the page that asked has gone: the wait is shielded, so a closed tab never takes an accepted wipe or Stop back.

Going ONLINE is only ever as new as its request: see ``src.ingest.arrival_epoch``, and :func:`while_asked` for a request whose page has dropped it.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import contextvars
import logging
import queue
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import Future

import anyio
from fastapi import HTTPException, Request

from src.api.ended_task import end
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)


class _Lane:
    """A few threads of its own, started with the first jobs. Daemon threads, because they wait for work for ever and must not keep the closed app alive; unlike the
    shared ones, Python does not wait for them at the end, so what must be finished then is waited for by name (:func:`finish_wipes`)."""

    def __init__(self, name: str, threads: int) -> None:
        self._name, self._want = name, threads
        self._jobs: queue.SimpleQueue[tuple[Future, Callable[[], object]]] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._open: set[Future] = set()  # handed over, not answered

    def submit[T](self, fn: Callable[[], T]) -> Future[T]:
        """Hand ``fn`` over. RuntimeError when not even one thread can be started."""
        with self._lock:
            if len(self._threads) < self._want:  # one more with each of the first jobs, so each of those has a thread of its own
                thread = threading.Thread(target=self._work, name=f"oo-control-{self._name}-{len(self._threads)}", daemon=True)
                try:
                    thread.start()
                    self._threads.append(thread)
                except RuntimeError:
                    if not self._threads:
                        raise  # with one or more running, the job waits for them instead
        done: Future[T] = Future()
        with self._lock:
            self._open.add(done)
        done.add_done_callback(self._answered)
        self._jobs.put((done, fn))
        return done

    def _answered(self, done: Future) -> None:
        with self._lock:
            self._open.discard(done)

    def busy(self) -> bool:
        with self._lock:
            return bool(self._open)

    def _work(self) -> None:
        while True:
            done, fn = self._jobs.get()
            if not done.set_running_or_notify_cancel():
                continue  # taken back while it waited for its turn (:func:`in_turn`)
            try:
                done.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - the caller's to see, as from any thread
                done.set_exception(exc)
            del done, fn  # an idle thread keeps no answer alive


_IN_ORDER = _Lane("order", 1)
#: Six: the end of what was under way for an airplane press, a Stop and a wipe (three: what the switch stops, the children, the children once more), and one to spare.
_AT_ONCE = _Lane("now", 6)
_POWER = _Lane("power", 1)
_ANSWER = _Lane("answer", 4)
#: Two: a second press of the wipe, while one is stuck on a dead drive, always could run.
_WIPE = _Lane("wipe", 2)


def _hand_over[T](lane: _Lane, fn: Callable[[], T]) -> Awaitable[T]:
    # the request's context goes with it, as it does for a plain ``def`` route (the arrival count, the route's name for the pool watch)
    context = contextvars.copy_context()

    def job() -> T:
        return context.run(fn)

    try:
        return asyncio.shield(asyncio.wrap_future(lane.submit(job)))
    except RuntimeError:
        _LOG.warning("no thread could be started for a control: it takes one of the shared ones")
        return asyncio.shield(asyncio.ensure_future(anyio.to_thread.run_sync(job)))


def in_order[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run ``fn`` after every earlier :func:`in_order` job. Handed over now; awaiting it waits for its answer."""
    return _hand_over(_IN_ORDER, fn)


#: Row 1495: how long an answer waits for the collector, in seconds. A stop waits up to 10 s for the loop's thread (``Scheduler.stop``), then the Wikipedia lane's: that is
#: the ordinary slow case and is waited for. Past this something is stuck, and what the person asked for has happened already or will not.
ANSWER_WITHIN_S = 15.0

#: What an answer says when a stop went that far without finishing: the network half is done.
STILL_STOPPING = "Offline for this app, but the collection has not finished stopping yet. Check the task manager."
#: What a press to go online is told when its turn did not come.
NOT_OPENED = "The app is still starting or stopping its collection, so nothing was opened to the network. Try again in a moment."


async def within[T](done: Awaitable[T], late: T) -> T:
    """The answer of a job handed over, or ``late`` when it takes longer than :data:`ANSWER_WITHIN_S` (row 1495: a collector that hangs held the answer of every later
    press). The job goes on; what goes wrong in it then is logged, since nobody waits for it any more."""
    job = asyncio.ensure_future(done)
    await asyncio.wait({job}, timeout=ANSWER_WITHIN_S)
    if job.done():
        return job.result()
    _LOG.warning("a control's job has not finished after %.0f s: it is answered without it", ANSWER_WITHIN_S)
    job.add_done_callback(_say_what_went_wrong)
    return late


def _say_what_went_wrong(job: asyncio.Future) -> None:
    if job.cancelled():
        return
    try:
        job.result()
    except Exception as exc:  # noqa: BLE001 - said, whatever it is
        log_failure(_LOG, "a control's job failed after it had been answered", exc, level=logging.WARNING)


async def in_turn[T](fn: Callable[[], T], late: Callable[[], T]) -> T:
    """:func:`in_order` for a press that OPENS something: when its turn has not come after :data:`ANSWER_WITHIN_S` it is taken back, for good, and refused (503), so a
    person told "nothing was opened" is never contradicted later. Once its turn has come it runs to its end, and an answer it is late for is ``late()``."""
    context = contextvars.copy_context()
    try:
        handed = _IN_ORDER.submit(lambda: context.run(fn))
    except RuntimeError:
        return await in_order(fn)  # which takes a shared thread, and says so
    job = asyncio.wrap_future(handed)
    await asyncio.wait({job}, timeout=ANSWER_WITHIN_S)
    if job.done():
        return job.result()
    if handed.cancel():
        _LOG.warning("a request to go online was dropped: its turn did not come within %.0f s", ANSWER_WITHIN_S)
        raise HTTPException(status_code=503, detail=NOT_OPENED)
    job.add_done_callback(_say_what_went_wrong)
    return late()


def at_once[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run ``fn`` now, beside everything else."""
    return _hand_over(_AT_ONCE, fn)


def start(fn: Callable[[], object]) -> None:
    """:func:`at_once` from a thread, with nobody waiting for the answer. Never raises."""
    try:
        _AT_ONCE.submit(fn)
    except RuntimeError:
        fn()  # no thread could be started: here, then


def wipe[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run the emergency wipe."""
    return _hand_over(_WIPE, fn)


def power_off[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Run the power button's work."""
    return _hand_over(_POWER, fn)


async def say_if_an_install_goes_on(out: dict, **also: object) -> dict:
    """Row 1026 (R1023): the answer that says "offline" waits, within a bound (20 s), until no AI install the app started is still downloading, and says so when one is
    (with ``also``). Its own lane: the wait never holds a later press. One can have been made meanwhile, so ``online`` is read again."""
    from src.ingest import kill_switch_active
    from src.llm.install_transport import offline_answer_wait

    if await _hand_over(_ANSWER, offline_answer_wait):
        out.update(also, ai_install_still_running=True)
    if "online" in out:
        out["online"] = not kill_switch_active()
    return out


#: How long a request to go online waits, in seconds, to be told that its page has dropped it, and how many turns of the event loop it then still gives the message.
#: A closed connection is noticed on the next turn, and the message takes a few more through each http middleware, so on a loop that is slow or has just stalled the time
#: alone is over before the message is here. Six middlewares need up to 26 (about 4 each, after a stall). Turns, not timers: a timer takes 15 ms on Windows.
_GONE_WAIT_S = 0.05
_GONE_TURNS = 50


async def _look(watch: asyncio.Future) -> None:
    """Wait for ``watch``: the time first, then the turns."""
    await asyncio.wait({watch}, timeout=_GONE_WAIT_S)
    for _ in range(_GONE_TURNS):
        if watch.done():
            return
        await asyncio.sleep(0)


@contextlib.asynccontextmanager
async def while_asked(request: Request) -> AsyncIterator[None]:
    """Around what opens the network for ``request``: 499, to nobody, when the page that sent it has closed the connection already, and nothing is opened when it closes
    it before the opening's turn has come (``src.ingest.watch_the_asker``).

    A press to go offline makes every open page drop its unanswered requests to go online (``src/static/oo-token.js``). While the event loop is stalled the server can
    read the offline press FIRST, on a connection already open, and the older request after it, on a new one; that one would then look like a new, deliberate act.
    Its connection is closed by then, and that is what is looked at here. Read with a wait, not ``is_disconnected``, which loses the message under the app's http
    middlewares. A connection that cannot be read counts as closed: the doubt opens nothing."""
    from src.ingest import watch_the_asker

    left = threading.Event()

    async def closed() -> None:
        try:
            while (await request.receive()).get("type") != "http.disconnect":
                pass  # what is left of a body the route does not read
        except Exception as exc:  # noqa: BLE001 - whatever it was, nobody is known to be there
            log_failure(_LOG, "the connection of a request to go online could not be read", exc, level=logging.WARNING)
        left.set()

    watch = asyncio.ensure_future(closed())
    try:
        await _look(watch)
        if left.is_set():
            _LOG.warning("a request to go online was dropped: its page had closed the connection")
            raise HTTPException(status_code=499, detail="The page that asked for this has closed the connection: nothing was opened to the network.")
        watch_the_asker(left)
        yield
    finally:
        await end(watch)  # not one cancel: it can be swallowed, and the press would then wait for ever


async def refuse_if_gone(request: Request) -> AsyncIterator[None]:
    """:func:`while_asked` as the FastAPI dependency of such a route."""
    async with while_asked(request):
        yield


def erase_first(fn: Callable[[], object]) -> None:
    """:func:`wipe` from a thread, which waits for it: the app's end waits for it too. Raises what ``fn`` raises."""
    _WIPE.submit(fn).result()


def wiping() -> bool:
    """Whether an emergency wipe is under way or handed over."""
    return _WIPE.busy()


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def finish_wipes(say: Callable[[str], None] = _say) -> None:
    """Let an emergency wipe that is still erasing finish, however long it takes. Called first by the app's own shutdown step, on a thread, which has no time limit and
    runs before uvicorn sends itself the stop signal again (row 1358: with a stop signal the process ended there, 30 s after it, with the wipe in the middle), and
    once more when the server has ended, for one that began meanwhile. In that second wait a stop signal ends it, and so does another Ctrl-C where the program hears it:
    started by the launcher, in the background of a script, it does so only while uvicorn runs. What cuts it all the same (a hard kill, a power cut) is asked about at
    the next start (:mod:`src.safety.wipe_marker`)."""
    if not _WIPE.busy():
        return
    _WAITED.set()
    with contextlib.suppress(Exception):  # a closed terminal must not cost the wait
        say("The emergency wipe is still erasing. The app closes when it has finished.")
    while _WIPE.busy():
        time.sleep(0.2)  # a sleep, so Ctrl-C is heard on Windows too


#: Set once :func:`finish_wipes` has waited, so a Ctrl-C that ended its wait is not answered with another one.
_WAITED = threading.Event()


@atexit.register
def _finish_wipes_at_exit() -> None:
    """For a server started another way than ``src.api.main``'s own ``serve`` (``python -m uvicorn``): Python ends the lanes' daemon threads right after this."""
    if not _WAITED.is_set():
        finish_wipes()
