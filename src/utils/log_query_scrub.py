"""Row 1237 (R1111): take past search text out of the ``api`` audit log.

Before 0.7 the ``api`` logger wrote every search and export request's query into ``audit/api.log`` at INFO
("Search request: query=..., source=..., limit=..., offset=..." and "Export request: format=..., query=..., source=..."),
whatever the history setting; 0.2.0 to 0.4.0 also wrote a request's whole URL, query string included, when it hit a rate
limit ("Rate limit exceeded for <address>: <url>"). The request lines now name the query's length and kind only
(``query_shape``). The lines older versions wrote stay on disk until something takes them out, so at start-up every ``api.log``
file (the rotated ones included) that changed since the last pass is rewritten without the query text: a request line keeps its
time, logger and level and says the query was removed; the lines a query with a line break spilled onto go with it (up to the
next line with a record's full shape: time, logger, level word); a rate-limit line keeps its URL up to the ``?``; every other
line is kept byte for byte. Lines are split on LF only, so a carriage return in a query stays inside its record. Each file is
replaced atomically (a temp beside it, flushed, moved over it), before the logger opens the file, and keeps its permissions.

That a pass finished is recorded in a marker beside the logs (counts only); a later start reads only the files changed since
then (the current ``api.log``, or lines an older version wrote after a downgrade), and a file with no such line is not touched.
Nothing is claimed that was not done: a file that could not be read or rewritten, a matching name that is a link or not a
regular file, a file with a second hard link (the other name would keep the old bytes), or a folder that could not be listed is
named in :data:`STATE` ``left``, the marker is not written, the next start tries again, ``/api/health`` shows it and the start
writes a warning.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path

#: The marker that says a pass finished (it names no query).
MARKER_NAME = ".api-log-query-text-removed.json"
_STAMP = rb"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - "
#: A record's first line, in its full shape: "YYYY-MM-DD HH:MM:SS - name - LEVEL - message". Only this ends a dropped query's
#: spill-over, so a line of typed text that merely starts with a date stays dropped.
_RECORD_START = re.compile(rb"^" + _STAMP + rb"[^\n]*? - (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) - ")
#: The two request lines that carried a query, in their old shapes only (the new export line also starts "Export request: format=").
_QUERY_LINE = re.compile(rb"^(" + _STAMP + rb"[^\n]*? - INFO - )(Search|Export) request: (?:query=|format=[^,\n]*, query=)")
#: 0.2.0 to 0.4.0's rate-limit line: the URL with its query string.
_RATE_LINE = re.compile(rb"^(" + _STAMP + rb"[^\n]*? - WARNING - Rate limit exceeded for [^\n?]*)\?")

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


def _lf_lines(data: bytes) -> list[bytes]:
    parts = data.split(b"\n")
    lines = [p + b"\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _scrubbed(data: bytes) -> tuple[bytes, int]:
    """``data`` with every query line rewritten and its spill-over lines dropped; the number of lines rewritten."""
    out: list[bytes] = []
    n = 0
    dropping = False
    for line in _lf_lines(data):
        end = b"\r\n" if line.endswith(b"\r\n") else (b"\n" if line.endswith(b"\n") else b"")
        m = _QUERY_LINE.match(line)
        if m:
            out.append(m.group(1) + m.group(2) + b" request: query removed (row 1237)" + end)
            n += 1
            dropping = True
            continue
        if dropping and not _RECORD_START.match(line):
            continue  # the rest of a query that held a line break: the same record
        dropping = False
        r = _RATE_LINE.match(line)
        if r:
            out.append(r.group(1) + b"?(query removed, row 1237)" + end)
            n += 1
            continue
        out.append(line)
    if out and data.endswith(b"\n") and not out[-1].endswith(b"\n"):
        out[-1] += b"\n"
    return b"".join(out), n


def _api_logs(folder: Path, base: str, since: float | None) -> tuple[list[Path], list[str]]:
    """The regular, singly linked ``base`` and ``base.N`` files to read (changed at or after ``since``), and the names that cannot be."""
    names = re.compile(re.escape(base) + r"(\.\d+)?")
    files: list[Path] = []
    left: list[str] = []
    try:
        entries = sorted(folder.iterdir())
    except FileNotFoundError:
        return [], []  # no log folder yet: nothing was ever written
    except OSError:
        return [], [folder.name + "/"]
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
        if since is None or st.st_mtime >= since:
            files.append(p)
    return files, left


def scrub_api_logs(folder: Path, base: str = "api.log") -> dict:
    """Rewrite ``folder``'s ``base`` log and its rotations (see the module). Never raises; updates and returns :data:`STATE`."""
    marker = folder / MARKER_NAME
    try:
        since: float | None = marker.stat().st_mtime
    except OSError:
        since = None
    files, left = _api_logs(folder, base, since)
    rewritten = lines = 0
    for path in files:
        try:
            data = path.read_bytes()
            new, n = _scrubbed(data)
            if n:
                from src.safety.file_lock import atomic_replace

                mode = stat.S_IMODE(path.stat().st_mode)
                atomic_replace(path, new)
                os.chmod(path, mode)  # the file keeps the permissions it had; a failure names it below
                rewritten += 1
                lines += n
        except Exception:  # noqa: BLE001 - a file that cannot be rewritten is named, never claimed
            left.append(path.name)
    done = not left
    if done and (since is None or rewritten):
        with contextlib.suppress(Exception):  # the work is done; without the marker the next start reads the files again
            from src.safety.file_lock import atomic_replace

            atomic_replace(marker, json.dumps({
                "row": 1237, "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "files": len(files), "rewritten": rewritten, "request_lines": lines,
            }))
    STATE.update(done=done, files=len(files), rewritten=rewritten, lines=lines, left=left)
    return STATE
