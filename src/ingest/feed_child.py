"""Row 1341: parse feeds in a child process that can be stopped.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

This file is run as a SCRIPT by ``src/ingest/feed_reader.py`` (``python -I -S <this file>``), never imported by
the app. It holds nothing of the app's: no database handle, no key, no setting, no proxy address, and an environment with only what
an interpreter needs. It sees the standard library, the folders feedparser is installed in, and its sibling
``feed_text.py``. Once those are loaded it refuses every connection, name lookup and program, and to open any file but a
Python module for reading (:func:`_refuse`): a guard against accidents, not a sandbox, since the parser is asked for none
of them.

It answers one feed after another until its input closes. A request is a small JSON header and the feed's text; the answer is
one JSON object with, for each entry, its link and its dates (and its title when asked). Nothing else of a feed leaves this
process. The parent holds the clock and the memory limit and ends this process when either is passed. On Linux this process also has
the system hold the memory limit (macOS takes the setting without enforcing it; Windows has the parent's job object). Two
bounds matter only once the parent is gone: a timer the system enforces while a feed is read, and a look at the parent's
process id while waiting for the next one.
"""

import importlib.util
import json
import os
import struct
import sys
import threading
import time
from contextlib import suppress

_HERE = os.path.dirname(os.path.abspath(__file__))
_MAX_HEADER = 65536
#: The most entries given back, in the feed's order, and the most their text may weigh together. The rest of a larger feed is
#: left out: the collector follows a few dozen entries of one read.
_MAX_ENTRIES = 20_000
_MAX_BYTES = 3_500_000
#: A longer link or title is left out by itself, so it takes no other entry's place; the parent refuses it too.
_MAX_LINK = 8192
_MAX_TITLE = 4096
_DATES = ("published_parsed", "updated_parsed", "created_parsed")


def _load_feed_text():
    spec = importlib.util.spec_from_file_location("feed_text", os.path.join(_HERE, "feed_text.py"))
    if spec is None or spec.loader is None:
        raise ImportError("feed_text")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _limit_system(memory: int) -> None:
    """No core dump (it would hold the feed), and the memory limit where the system enforces one."""
    try:
        import resource
    except ImportError:  # Windows
        return
    with suppress(ValueError, OSError):
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform.startswith("linux"):
        for which in (resource.RLIMIT_AS, resource.RLIMIT_DATA):
            with suppress(ValueError, OSError):
                resource.setrlimit(which, (memory, memory))


_REFUSED = ("socket.", "subprocess.", "os.system", "os.exec", "os.fork", "os.posix_spawn", "os.spawn", "os.startfile", "os.kill",
            "os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.link", "os.symlink", "os.truncate", "ctypes.")
_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _refuse(event: str, args: tuple) -> None:
    if event == "open":
        # A module loaded late is still read; nothing else is opened.
        path, mode, flags = args
        if isinstance(path, str) and path.endswith((".py", ".pyc", ".so", ".pyd")) and mode in ("r", "rb", None) and not flags & _WRITES:
            return
    elif not event.startswith(_REFUSED):
        return
    raise PermissionError("refused in the feed reader")


def _read_exactly(stream, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise EOFError
    return data


def read_frame(stream, limit: int) -> bytes:
    """One length-prefixed message. ``EOFError`` when the other side is gone, ``ValueError`` when it is too long."""
    (size,) = struct.unpack(">Q", _read_exactly(stream, 8))
    if size > limit:
        raise ValueError("message too long")
    return _read_exactly(stream, size)


def write_frame(stream, data: bytes) -> None:
    stream.write(struct.pack(">Q", len(data)))
    stream.write(data)
    stream.flush()


def _watch_parent(parent: int) -> None:
    # While waiting for a feed: the input closes when the parent ends, unless another process still holds the other end.
    while True:
        time.sleep(2)
        if os.getppid() != parent:
            os._exit(0)


def _arm(seconds: float) -> None:
    """End this process after ``seconds`` even if nobody is left to do it. The system does it, so a busy parser cannot delay it.
    Windows has no such timer; there the job object ends the process with its parent."""
    try:
        import signal

        signal.setitimer(signal.ITIMER_REAL, seconds)
    except (ImportError, AttributeError, ValueError, OSError):
        pass


def _plain(value, limit: int):
    return value if isinstance(value, str) and len(value) <= limit else None


def _numbers(value):
    try:
        parts = [int(n) for n in tuple(value)[:6]]
    except (TypeError, ValueError, OverflowError):
        return None
    return parts if len(parts) == 6 else None


def read(feed_text, text: str, titles: bool) -> bytes:
    parsed = feed_text.parse_feed_text(text)
    rows: list[bytes] = []
    size = 0
    for e in parsed.entries[:_MAX_ENTRIES]:
        row = [_plain(e.get("link"), _MAX_LINK), *(_numbers(e.get(field)) for field in _DATES)]
        if titles:
            row.append(_plain(e.get("title"), _MAX_TITLE))
        packed = json.dumps(row, ensure_ascii=False).encode("utf-8", "replace")
        size += len(packed) + 1
        if size > _MAX_BYTES:
            break
        rows.append(packed)
    version = json.dumps(_plain(parsed.get("version"), 32) or "").encode("ascii")
    return b'{"version": ' + version + b', "entries": [' + b",".join(rows) + b"]}"


def main() -> int:
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    sys.dont_write_bytecode = True
    try:
        first = json.loads(read_frame(stdin, _MAX_HEADER).decode("utf-8"))
    except EOFError:
        return 0
    sys.path.extend(p for p in first["paths"] if p not in sys.path)
    try:
        feed_text = _load_feed_text()
    except ImportError:
        return 1
    _limit_system(int(first["memory"]))
    sys.addaudithook(_refuse)
    if hasattr(os, "getppid") and os.name != "nt":
        threading.Thread(target=_watch_parent, args=(int(first["parent"]),), name="oo-feed-parent-watch", daemon=True).start()
    write_frame(stdout, json.dumps({"ready": os.getpid()}).encode("ascii"))
    while True:
        try:
            header = json.loads(read_frame(stdin, _MAX_HEADER).decode("utf-8"))
            body = read_frame(stdin, int(header["size"]))
        except EOFError:
            return 0
        _arm(float(header["seconds"]) + 5)
        try:
            answer = read(feed_text, body.decode("utf-8"), header.get("titles") is True)
        except MemoryError:
            answer = b'{"error": "memory"}'
        except Exception as exc:  # noqa: BLE001 - the feed is unreadable; the parent decides what that means
            answer = json.dumps({"error": type(exc).__name__}).encode("ascii")
        del body
        write_frame(stdout, answer)
        del answer
        _arm(0)


if __name__ == "__main__":
    sys.exit(main())
