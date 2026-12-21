"""Row 1237 (R1111): take past search text out of the ``api`` audit log.

Before 0.7 the ``api`` logger wrote every search and export request's query into ``audit/api.log`` at INFO
("Search request: query=..., source=..., limit=..., offset=..." and "Export request: format=..., query=..., source=..."),
whatever the history setting. Those lines now name the query's length and kind only (``query_shape``). The lines older
versions wrote stay on disk until something takes them out, so at the first start after the update every ``api.log`` file
(the rotated ones included) is rewritten without the query text: each such line keeps its time, logger and level and says the
query was removed; the lines a query with a line break spilled onto (they carry no time stamp of their own) go with it; every
other line is kept byte for byte. Each file is replaced atomically (a temp beside it, flushed, moved over it), before the
logger opens the file. That it was done is recorded in a marker beside the logs, so it runs once; a file that could not be
rewritten is not claimed: the marker is not written, the next start tries again, and :data:`STATE` says which files are left
(``/api/health`` shows it and the start-up writes a warning).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

#: The marker that says the rewrite is done (it names no query).
MARKER_NAME = ".api-log-query-text-removed.json"
#: A record's first line, as ``logging_config``'s formatter writes it: "YYYY-MM-DD HH:MM:SS - name - LEVEL - message".
_RECORD_START = re.compile(rb"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - ")
#: The two request lines that carried a query: everything after the marker word is what goes.
_QUERY_LINE = re.compile(rb"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - [^\n]*? - INFO - )(Search request: query=|Export request: format=)")
_REMOVED = {
    b"Search request: query=": b"Search request: query removed (row 1237)",
    b"Export request: format=": b"Export request: query removed (row 1237)",
}

#: What the last run found: ``{"done": bool, "files": int, "rewritten": int, "lines": int, "left": [file names]}``.
STATE: dict = {"done": None, "files": 0, "rewritten": 0, "lines": 0, "left": []}


def query_shape(query: str | None) -> str:
    """What a log line keeps of a query: its length in characters and its kind, never its text."""
    q = query or ""
    if not q.strip():
        kind = "none"
    elif re.search(r'["()*:]|(^|\s)-\S|\b(AND|OR|NOT|NEAR)\b', q):
        kind = "advanced"
    else:
        kind = "words"
    return f"length={len(q)}, kind={kind}"


def _scrubbed(data: bytes) -> tuple[bytes, int]:
    """``data`` with every query line rewritten and its spill-over lines dropped; the number of request lines rewritten."""
    out: list[bytes] = []
    n = 0
    dropping = False
    for line in data.splitlines(keepends=True):
        m = _QUERY_LINE.match(line)
        if m:
            end = b"\r\n" if line.endswith(b"\r\n") else (b"\n" if line.endswith(b"\n") else b"")
            out.append(m.group(1) + _REMOVED[m.group(2)] + end)
            n += 1
            dropping = True
            continue
        if dropping and not _RECORD_START.match(line):
            continue  # the rest of a query that held a line break: the same record, no time stamp of its own
        dropping = False
        out.append(line)
    if dropping and out and not out[-1].endswith(b"\n") and data.endswith(b"\n"):
        out[-1] += b"\n"
    return b"".join(out), n


def _api_logs(folder: Path, base: str) -> list[Path]:
    names = re.compile(re.escape(base) + r"(\.\d+)?")
    try:
        return sorted(p for p in folder.iterdir() if names.fullmatch(p.name) and p.is_file() and not p.is_symlink())
    except OSError:
        return []


def scrub_api_logs(folder: Path, base: str = "api.log") -> dict:
    """Rewrite ``folder``'s ``base`` log and its rotations once (see the module). Never raises; updates and returns :data:`STATE`."""
    marker = folder / MARKER_NAME
    if marker.exists():
        STATE.update(done=True, files=0, rewritten=0, lines=0, left=[])
        return STATE
    files = _api_logs(folder, base)
    rewritten = lines = 0
    left: list[str] = []
    for path in files:
        try:
            data = path.read_bytes()
            new, n = _scrubbed(data)
            if n:
                from src.safety.file_lock import atomic_replace

                mode = path.stat().st_mode & 0o777
                atomic_replace(path, new)
                with contextlib.suppress(OSError):
                    os.chmod(path, mode)  # the file keeps the permissions it had
                rewritten += 1
                lines += n
        except Exception:  # noqa: BLE001 - a file that cannot be rewritten is named, never claimed
            left.append(path.name)
    done = not left
    if done:
        try:
            from src.safety.file_lock import atomic_replace

            atomic_replace(marker, json.dumps({
                "row": 1237, "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "files": len(files), "rewritten": rewritten, "request_lines": lines,
            }))
        except Exception:  # noqa: BLE001 - the work is done; without the marker the next start reads the files again (a no-op)
            pass
    STATE.update(done=done, files=len(files), rewritten=rewritten, lines=lines, left=left)
    return STATE
