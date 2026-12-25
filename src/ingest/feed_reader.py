"""Row 1341: the app's side of the feed reader, a child process held to time, memory and size limits.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

:func:`read_feed` hands a feed's text to ``src/ingest/feed_child.py`` and gives back each entry's link and dates. The app's
own process never parses a feed.

* **Limits, held from this side on every system.** The wall clock (:func:`allowed_seconds`, longer for a larger feed) and the
  child's memory in use, looked at every :data:`_LOOK_S` seconds. Where the system can hold a memory limit by itself it does
  as well: the child's own resource limit on Linux, a job object on Windows.
* **What comes back is not trusted**: its size is bounded before it is read, and every field is checked.
* **The child ends** when a limit is passed, when it has been idle for :data:`_IDLE_S` seconds, after
  :data:`_FEEDS_PER_CHILD` feeds or :data:`_CHARS_PER_CHILD` characters, at :func:`stop_all` (Stop, airplane mode, the panic
  wipe, the app's shutdown), and by itself when the app is gone.
* **A feed that was not read** comes back with ``not_read`` set. It is a failed read of that feed, never a verdict on its source.
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import logging
import os
import queue
import struct
import subprocess
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from src.ingest import child_job, kill_switch_active
from src.ingest.pdf import _child_env, _child_interpreter, _limit
from src.monitoring.secret_scrub import log_failure
from src.safety.children import may_start

_LOG = logging.getLogger(__name__)
_CHILD_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feed_child.py")

#: Children at once. Each may use the whole memory limit.
MAX_CHILDREN = 2
_START_S = 60.0
_LOOK_S = 0.05
_IDLE_S = 60.0
_FEEDS_PER_CHILD = 500
_CHARS_PER_CHILD = 50_000_000

#: The most an answer may weigh (the child stops adding entries before it, ``feed_child._MAX_BYTES``).
_MAX_ANSWER = 4 * 1024 * 1024
#: The most entries taken from an answer (``feed_child._MAX_ENTRIES``).
_MAX_ENTRIES = 20_000
_MAX_LINK = 8192
_MAX_TITLE = 4096

#: The most of a feed that is sent (``feed_text.MAX_FEED_CHARS``, which the app cannot import without the parser).
_MAX_CHARS = 10 * 1024 * 1024


@dataclass(frozen=True)
class FeedRead:
    """What the app takes from a feed, or why it took nothing.

    ``not_read`` is None when the feed was read, else ``time``, ``memory`` or ``size`` (a limit), ``unreadable`` (the parser gave
    up), ``ended`` (the reader stopped by itself), ``start`` (the reader could not be run or heard: this app's own fault, not the feed's)
    or ``stopped`` (:func:`stop_all`: the person's own doing)."""

    #: ``{"link": str | None, "published_parsed" / "updated_parsed" / "created_parsed": tuple of 6 numbers | None}``, and
    #: ``"title"`` when asked.
    entries: list[dict[str, Any]] = field(default_factory=list)
    version: str = ""
    not_read: str | None = None


def allowed_seconds(chars: int) -> float:
    """15 s, plus 4.5 s for each million characters (60 s for the largest feed), up to ``OO_FEED_MAX_SECONDS`` when it is set."""
    seconds = 15.0 + 4.5 * chars / 1_000_000
    ceiling = _limit("OO_FEED_MAX_SECONDS", 0, 3600) if os.getenv("OO_FEED_MAX_SECONDS") else 0
    return min(seconds, float(ceiling)) if ceiling else seconds


def memory_limit() -> int:
    """The child's memory limit in bytes (``OO_FEED_MAX_MEMORY_MB``, default 768)."""
    return _limit("OO_FEED_MAX_MEMORY_MB", 768, 8192) * 1024 * 1024


_LOCK = threading.RLock()  # re-entrant: the kill switch takes it, from any thread
_LIVE: set[_Child] = set()
_IDLE: list[_Child] = []
_SLOTS = threading.BoundedSemaphore(MAX_CHILDREN)
_STOPS = 0  # counts stop_all; a read that began before one never starts a child after it
_REFUSING = False  # a panic wipe is running


def _library_paths() -> list[str]:
    """Where feedparser and the one module it needs live, found without importing either into the app."""
    found: list[str] = []
    for name in ("feedparser", "sgmllib"):
        with suppress(ImportError, ValueError):
            spec = importlib.util.find_spec(name)
            origin = getattr(spec, "origin", None)
            if origin:
                folder = os.path.dirname(os.path.abspath(origin))
                folder = os.path.dirname(folder) if name == "feedparser" else folder
                if folder not in found:
                    found.append(folder)
    return found


def _send(stream: Any, data: bytes) -> None:
    stream.write(struct.pack(">Q", len(data)))
    stream.write(data)
    stream.flush()


def _receive(stream: Any, longest: int) -> bytes | None:
    """The child's next message; None when it has ended; empty when the message is longer than ``longest``."""
    head = stream.read(8)
    if len(head) != 8:
        return None
    (size,) = struct.unpack(">Q", head)
    if size > longest:
        return b""
    data = stream.read(size)
    return data if len(data) == size else None


class _Child:
    """One reader process and the one thread that talks to it, so a caller never blocks on a pipe."""

    def __init__(self) -> None:
        self.feeds = 0
        self.chars = 0
        self.pid = 0
        self._ask: queue.SimpleQueue[tuple[bytes, bytes] | None] = queue.SimpleQueue()
        self._answer: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._job: Any = None
        self._memory: Any = None
        self._process = subprocess.Popen(  # noqa: S603 - fixed argv: an interpreter and our own script
            [_child_interpreter() or sys.executable, "-I", "-S", _CHILD_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_child_env(),
            cwd=os.path.dirname(os.path.abspath(__file__)),
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )

    def start(self) -> None:
        threading.Thread(target=self._talk, daemon=True, name="oo-feed-reader").start()

    def end(self) -> None:
        """Kill the process. Never waits: its own thread collects it."""
        # poll() and the kill are Popen's own: it never signals a process it has already collected.
        with suppress(OSError):
            self._process.kill()
        self._ask.put(None)  # wakes its thread when that was waiting for a feed

    def _talk(self) -> None:
        process = self._process
        try:
            assert process.stdin is not None and process.stdout is not None
            first = {"paths": _library_paths(), "parent": os.getpid(), "memory": memory_limit()}
            _send(process.stdin, json.dumps(first).encode("utf-8"))
            self._answer.put(_receive(process.stdout, 65536))
            while True:
                try:
                    request = self._ask.get(timeout=_IDLE_S)
                except queue.Empty:
                    with _LOCK:
                        if self not in _IDLE:
                            continue  # being handed a feed right now
                        _IDLE.remove(self)
                    return
                if request is None:
                    return
                for part in request:
                    _send(process.stdin, part)
                answer = _receive(process.stdout, _MAX_ANSWER)
                self._answer.put(answer)
                if not answer:
                    return
        except OSError:  # it ended while it was being written to
            pass
        finally:
            self.end()
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)
            child_job.close(self._job)
            with _LOCK:
                _LIVE.discard(self)
                if self in _IDLE:
                    _IDLE.remove(self)
            self._answer.put(None)

    def ready(self) -> bool:
        """Wait for the child to say it is up, then put the system's own memory limit on it."""
        try:
            said = json.loads(self._answer.get(timeout=_START_S) or b"{}")
        except (queue.Empty, ValueError):
            return False
        pid = said.get("ready") if isinstance(said, dict) else None
        if not isinstance(pid, int):
            return False
        # Its own word for its id: on Windows the process started can be a launcher and this its child. Nothing of a feed has
        # reached it yet.
        self.pid = pid if os.name == "nt" else self._process.pid
        self._job = child_job.limit_child_memory(self.pid, memory_limit())
        if os.name == "nt" and self._job is None:
            _LOG.warning("feed reader: the system's memory limit could not be applied; the app's own look at it still holds")
        try:
            import psutil

            self._memory = psutil.Process(self.pid)
        except Exception as exc:  # noqa: BLE001 - said, and the time limit still holds
            log_failure(_LOG, "feed reader: the app cannot look at its memory in use", exc, level=logging.WARNING)
        return True

    def _in_use(self) -> int:
        if self._memory is None:
            return 0
        try:
            return int(self._memory.memory_info().rss)
        except Exception:  # noqa: BLE001 - the process has ended: its answer, or the lack of one, says so
            return 0

    def ask(self, text: str, titles: bool) -> tuple[bytes, str | None]:
        """``(the answer, None)``, or nothing and why. The caller ends this child in the second case."""
        seconds, limit = allowed_seconds(len(text)), memory_limit()
        body = text.encode("utf-8", "replace")
        header = json.dumps({"size": len(body), "seconds": seconds, "titles": titles}).encode("ascii")
        self.feeds += 1
        self.chars += len(text)
        until = time.monotonic() + seconds
        self._ask.put((header, body))
        while True:
            try:
                answer = self._answer.get(timeout=_LOOK_S)
            except queue.Empty:
                if time.monotonic() > until:
                    return b"", "time"
                if self._in_use() > limit:
                    return b"", "memory"
                continue
            if answer is None:
                return b"", "ended"
            return (answer, None) if answer else (b"", "size")

    def alive(self) -> bool:
        return self._process.poll() is None

    def worn(self) -> bool:
        return self.feeds >= _FEEDS_PER_CHILD or self.chars >= _CHARS_PER_CHILD


def stop_all(*, refuse: bool | None = None) -> None:
    """End every reader now; a read in progress comes back as ``stopped``. Never waits, never raises.

    ``refuse=True`` refuses every later read as well, until a call with ``refuse=False``: for the panic wipe, which engages the
    kill switch only once the erase is done. A wipe that fails on the way leaves them refused until a restart, like its folder."""
    global _STOPS, _REFUSING
    with _LOCK:
        _STOPS += 1
        _REFUSING = _REFUSING if refuse is None else refuse
        children = list(_LIVE)
        _IDLE.clear()
    for child in children:
        with suppress(Exception):
            child.end()


atexit.register(stop_all)


def _take(stops: int) -> _Child | None:
    """A child that is up, a waiting one first; None when none could be had, or a stop came."""
    with _LOCK:
        if stops != _STOPS:
            return None
        while _IDLE:
            waiting = _IDLE.pop()
            if waiting.alive():
                return waiting
            waiting.end()  # ended by something else while it waited: not this feed's doing
    child: _Child | None = None
    up = False
    try:
        child = _Child()
        with _LOCK:
            _LIVE.add(child)
            stopped = stops != _STOPS
        child.start()
        up = not stopped and child.ready()
    except Exception as exc:  # noqa: BLE001 - no process, thread or memory to be had: the reader could not be run
        log_failure(_LOG, "the feed reader could not be started", exc, level=logging.WARNING)
        with _LOCK:
            _LIVE.discard(child)  # its thread, which would do this, may never have started
    finally:
        if child is not None and not up:
            child.end()
    return child if up else None


def read_feed(text: str, *, titles: bool = False) -> FeedRead:
    """The feed in ``text``, already decoded. Never raises: what went wrong is in ``not_read``."""
    text = text[:_MAX_CHARS]
    with _LOCK:
        stops = _STOPS
    if _REFUSING or kill_switch_active() or not may_start():  # after the count above: a Stop or a wipe is seen here, or ends the child this read starts
        return FeedRead(not_read="stopped")
    read = FeedRead(not_read="start")
    with _SLOTS:
        child = None
        keep = False
        try:
            child = _take(stops)
            if child is not None:
                answer, why = child.ask(text, titles)
                read = _checked(answer, titles) if why is None else FeedRead(not_read=why)
        except Exception as exc:  # noqa: BLE001 - the app is out of memory or threads: its own fault, not the feed's
            log_failure(_LOG, "a feed's answer could not be taken", exc, level=logging.WARNING)
            read = FeedRead(not_read="start")
        finally:
            with _LOCK:
                stopped = stops != _STOPS
                if child is not None and read.not_read is None and not stopped and child in _LIVE and not child.worn():
                    _IDLE.append(child)
                    keep = True
            if child is not None and not keep:
                child.end()
    if stopped and read.not_read:
        return FeedRead(not_read="stopped")
    if read.not_read:
        _LOG.info("a feed of %d characters was not read (%s)", len(text), read.not_read)
    return read


def _text(value: Any, longest: int) -> str | None:
    if not isinstance(value, str) or len(value) > longest:
        return None
    return value.encode("utf-8", "replace").decode("utf-8")  # half a character cannot be stored


def _date(value: Any) -> tuple[int, ...] | None:
    if not isinstance(value, list) or len(value) != 6:
        return None
    if not all(isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 9999 for n in value):
        return None
    return tuple(value)


def _checked(answer: bytes, titles: bool) -> FeedRead:
    try:
        said = json.loads(answer)
    except (ValueError, RecursionError):
        said = None
    if not isinstance(said, dict):
        return FeedRead(not_read="ended")
    if "error" in said:
        return FeedRead(not_read="memory" if said["error"] == "memory" else "unreadable")
    rows = said.get("entries")
    if not isinstance(rows, list) or not all(isinstance(r, list) and len(r) == (5 if titles else 4) for r in rows):
        return FeedRead(not_read="ended")
    if len(rows) > _MAX_ENTRIES:
        return FeedRead(not_read="size")
    entries = []
    for row in rows:
        entry: dict[str, Any] = {
            "link": _text(row[0], _MAX_LINK),
            "published_parsed": _date(row[1]),
            "updated_parsed": _date(row[2]),
            "created_parsed": _date(row[3]),
        }
        if titles:
            entry["title"] = _text(row[4], _MAX_TITLE)
        entries.append(entry)
    return FeedRead(entries=entries, version=_text(said.get("version"), 32) or "")
