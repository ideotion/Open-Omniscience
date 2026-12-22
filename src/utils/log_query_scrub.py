"""Row 1237 (R1111): take past search text out of the ``api`` audit log.

Before 0.7 the ``api`` logger wrote every search and export request's query into ``audit/api.log`` at INFO
("Search request: query=..., source=..., limit=..., offset=..." and "Export request: format=..., query=..., source=..."),
whatever the history setting. 0.2.0 to 0.4.0 also wrote a request's whole URL, query string included, when it hit a rate limit
("Rate limit exceeded for <address>: <url>"), and the route-level catch-all ("unhandled error on <method> <path>") wrote the
error's text and, for a database error, the bound values (``[parameters: (...)]``, a search's MATCH text among them). The
request lines now name the query's length and kind only (``query_shape``).

The lines older versions wrote stay on disk until something takes them out, so at start-up, before the logger opens its file,
every ``api.log`` file (the rotated ones included) is rewritten without that text:

- a request line in an old shape (anything after "Search request: " or "Export request: " that is not the new shape) keeps its
  time, logger and level and says the query was removed, and the lines a query with a line break spilled onto go with it (up
  to the next line with a record's full shape: time, logger, level word);
- a rate-limit line keeps its URL up to the ``?``;
- a ``[parameters: ...]`` line says the parameters were removed, and in an "unhandled error on" record every line that is not a
  traceback frame (the error's own text) says the text was removed; the frames (file, line, code) are kept;
- every other line is kept byte for byte. Lines are split on LF only, so a carriage return in a query stays inside its record.

Every pattern is anchored on the logger name having no space, so a crafted line costs one attempt per line (linear time), and
a rewritten line never matches again. A file is rewritten only when it holds such a line, under ``file_lock`` (two starts at
once cannot both replace it), through a temp created with the file's own permissions, flushed and moved over it.

A marker beside the logs (counts and each file's fingerprint: inode, size, modification time) records a finished pass; a later
start reads a file only when its fingerprint changed (the live ``api.log``, a newly rotated one, a file copied or restored into
the folder), so neither the clock nor a preserved modification time can hide one. Nothing is claimed that was not done: a file
that could not be read or rewritten, a matching name that is a link or not a regular file, a file with a second hard link (the
other name would keep the old bytes), or a folder that could not be listed is named in :data:`STATE` ``left``, the marker is
not written, the next start tries again, ``/api/health`` shows it and the start writes a warning.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import stat
from datetime import UTC, datetime
from pathlib import Path

#: The marker that says a pass finished (it names no query).
MARKER_NAME = ".api-log-query-text-removed.json"
#: Time and logger name: the formatter's "YYYY-MM-DD HH:MM:SS - name - ", with a name that holds no space (every "api" logger).
_HEAD = rb"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - [^\s]+ - "
_RECORD_START = re.compile(rb"^" + _HEAD + rb"(?:DEBUG|INFO|WARNING|ERROR|CRITICAL) - ")
_REMOVED = b"query removed (row 1237)"
#: A request line in any shape but the new one (length and kind; the export's format only as csv, json or "(other)").
_REQUEST_LINE = re.compile(
    rb"^(" + _HEAD + rb"INFO - (?:Search|Export) request: )"
    rb"(?!(?:length=\d+, kind=(?:none|words|advanced), limit=\d+, offset=\d+"
    rb"|format=(?:csv|json|\(other\)), length=\d+, kind=(?:none|words|advanced)|" + re.escape(_REMOVED) + rb")\r?\n?\Z)"
)
_RATE_LINE = re.compile(rb"^(" + _HEAD + rb"WARNING - Rate limit exceeded for [^\n?]*)\?(?!\(" + re.escape(_REMOVED) + rb"\))")
#: 0.2.0 to 0.4.0's catch-all ("unhandled error on GET /path"); from 0.5.0 it reads "unhandled error on route ..." and its traceback
#: holds no driver text (``log_failure``), so those records are left as they are.
_UNHANDLED = re.compile(rb"^" + _HEAD + rb"ERROR - unhandled error on (?!route )")
_PARAMETERS = re.compile(rb"^\[parameters: (?!removed \(row 1237\)\])")
_TEXT_REMOVED = b"(error text removed, row 1237)"
#: Traceback lines that carry no error text: a frame's "File" line (the source line under it is kept too), a caret marker, the
#: header and the chaining sentences, and lines already rewritten. Every other line of such a record is the error's own text.
_FRAME_FILE = re.compile(rb'^[ \t]+File "[^\n]*", line \d+')
_FRAME = re.compile(
    rb"^(?:[ \t]+[\^~]+[ \t]*\r?\n?\Z|Traceback \(most recent call last\):\r?\n?\Z"
    rb"|During handling of the above exception, another exception occurred:\r?\n?\Z"
    rb"|The above exception was the direct cause of the following exception:\r?\n?\Z"
    rb"|\(Background on this error at: https://sqlalche\.me/e/[\w/]+\)\r?\n?\Z"
    rb"|\[parameters: removed \(row 1237\)\]|" + re.escape(_TEXT_REMOVED) + rb")"
)
_NEEDLES = (b"request: ", b"Rate limit exceeded for ", b"[parameters: ", b"unhandled error on ")

#: What the last run found: ``{"done": bool, "files": int, "rewritten": int, "lines": int, "left": [names]}``.
STATE: dict = {"done": None, "files": 0, "rewritten": 0, "lines": 0, "left": []}


def query_shape(query: str | None) -> str:
    """What a log line keeps of a query: its length in characters and its kind, never its text. The kind follows the search
    parser (``src/database/fts.py``): quotes, brackets, ``*``, a column filter, an operator word in any case, or a minus before
    a letter, a quote, a bracket or ``_`` make it ``advanced``."""
    q = query or ""
    if not q.strip():
        kind = "none"
    elif re.search(r'["()*:]|(?:^|[\s(])-(?:[^\W\d]|["(_])|\b(?:AND|OR|NOT|NEAR)\b', q, re.IGNORECASE):
        kind = "advanced"
    else:
        kind = "words"
    return f"length={len(q)}, kind={kind}"


def _lf_lines(data: bytes):
    start = 0
    size = len(data)
    while start < size:
        nl = data.find(b"\n", start)
        stop = size if nl < 0 else nl + 1
        yield data[start:stop]
        start = stop


def _scrubbed(data: bytes) -> tuple[bytes, int]:
    """``data`` with every line that carries search or error text rewritten (see the module); the number of lines rewritten."""
    if not any(n in data for n in _NEEDLES):
        return data, 0
    out = bytearray()
    n = 0
    record = b""  # "request" (drop spill-over), "unhandled" (keep frames only) or "" (keep)
    after_file = False  # the line under a frame's "File" line is its source code
    for line in _lf_lines(data):
        end = b"\r\n" if line.endswith(b"\r\n") else (b"\n" if line.endswith(b"\n") else b"")
        if _RECORD_START.match(line):
            record = b""
            after_file = False
            m = _REQUEST_LINE.match(line)
            if m:
                out += m.group(1) + _REMOVED + end
                n += 1
                record = b"request"
                continue
            r = _RATE_LINE.match(line)
            if r:
                out += r.group(1) + b"?(" + _REMOVED + b")" + end
                n += 1
                continue
            if _UNHANDLED.match(line):
                record = b"unhandled"
            out += line
            continue
        if record == b"request":
            continue  # the rest of a query that held a line break: the same record
        if _PARAMETERS.match(line):
            out += b"[parameters: removed (row 1237)]" + end
            n += 1
            after_file = False
            continue
        if record == b"unhandled" and line.strip():
            if _FRAME_FILE.match(line):
                after_file = True
                out += line
                continue
            if after_file and line[:1] in (b" ", b"\t"):
                after_file = False
                out += line
                continue
            after_file = False
            if not _FRAME.match(line):
                out += _TEXT_REMOVED + end
                n += 1
                continue
        out += line
    if data.endswith(b"\n") and not out.endswith(b"\n"):
        out += b"\n"
    return bytes(out), n


def _fingerprint(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def _api_logs(folder: Path, base: str) -> tuple[list[tuple[Path, os.stat_result]], list[str], bool]:
    """The regular, singly linked ``base`` and ``base.N`` files, the names that cannot be read here, and whether the folder exists."""
    names = re.compile(re.escape(base) + r"(\.\d+)?")
    files: list[tuple[Path, os.stat_result]] = []
    left: list[str] = []
    try:
        entries = sorted(folder.iterdir())
    except FileNotFoundError:
        return [], [], False  # no log folder yet: nothing was ever written
    except OSError:
        return [], [folder.name + "/"], True
    for p in entries:
        if not names.fullmatch(p.name):
            continue
        try:
            st = p.lstat()
        except OSError:
            left.append(p.name)
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            left.append(p.name)  # a link, a folder, a second hard link: not rewritten here, so never claimed
            continue
        files.append((p, st))
    return files, left, True


def _replace_keeping_mode(path: Path, data: bytes, mode: int) -> None:
    """Write ``data`` to a temp beside ``path`` created with ``mode``, flush it and move it over ``path``; the temp goes on failure."""
    from src.paths import refuse_if_erased
    refuse_if_erased(path)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}")  # never one a killed start left
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp, mode)  # the umask narrowed the create mode; the file keeps exactly the permissions it had
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def scrub_api_logs(folder: Path, base: str = "api.log") -> dict:
    """Rewrite ``folder``'s ``base`` log and its rotations (see the module). Never raises; updates and returns :data:`STATE`."""
    try:
        return _scrub(folder, base)
    except Exception:  # noqa: BLE001 - start-up goes on; nothing is claimed
        STATE.update(done=False, files=0, rewritten=0, lines=0, left=[base])
        return STATE


def _sweep_own_temps(folder: Path, base: str) -> None:
    """Remove the temps a killed earlier pass left (they hold rewritten lines only)."""
    own = re.compile(re.escape(base) + r"(\.\d+)?\.tmp\.\d+\.[0-9a-f]{12}")
    with contextlib.suppress(OSError):
        for p in folder.iterdir():
            if own.fullmatch(p.name) and p.is_file() and not p.is_symlink():
                with contextlib.suppress(OSError):
                    p.unlink()


def _scrub(folder: Path, base: str) -> dict:
    marker = folder / MARKER_NAME
    try:
        seen = json.loads(marker.read_text(encoding="utf-8")).get("seen")
    except (OSError, ValueError, AttributeError, RecursionError):
        seen = None
    if not isinstance(seen, dict):
        seen = {}
    clean = [v for v in seen.values() if isinstance(v, list)]
    _sweep_own_temps(folder, base)
    files, left, exists = _api_logs(folder, base)
    read = rewritten = lines = 0
    after: dict[str, list[int]] = {}
    for path, st in files:
        if _fingerprint(st) in clean:  # read clean before, under this name or another (a rotation renames)
            after[path.name] = _fingerprint(st)
            continue
        try:
            from src.safety.file_lock import file_lock

            with file_lock(path, create_folder=False):
                data = path.read_bytes()
                read += 1
                new, n = _scrubbed(data)
                if n:
                    _replace_keeping_mode(path, new, stat.S_IMODE(path.stat().st_mode))
                    rewritten += 1
                    lines += n
                after[path.name] = _fingerprint(path.stat())
        except Exception:  # noqa: BLE001 - a file that cannot be rewritten is named, never claimed
            left.append(path.name)
    done = not left
    if done and exists and (read or after != seen):
        with contextlib.suppress(Exception):  # the work is done; without the marker the next start reads the files again
            from src.safety.file_lock import atomic_replace

            atomic_replace(marker, json.dumps({
                "row": 1237, "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "rewritten": rewritten, "lines": lines, "seen": after,
            }))
    STATE.update(done=done, files=read, rewritten=rewritten, lines=lines, left=left)
    return STATE
