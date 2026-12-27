"""Row 1241 (R1112, R1131): take past typed text out of the app's other logs.

Before 0.7.1 these lines wrote what a person typed or chose (0.2.0 to 0.7.0, the shapes below are each version's own):

- ``source_management_api.log``: a source search, a discovery topic, a group's name, group and metadata bodies, a tag pattern,
  tags, a source's request body (its name, domain and tags) and the list filters (``q``, tags, languages, countries, types);
- ``source_manager.log``: group names, tag patterns, tags, source names and domains;
- ``duckduckgo.log``: the discovery topic (in the search lines too, whose query is built from it) and the addresses of the
  results and feeds it found;
- ``api.keyword.log`` and ``api.log`` (``api.keyword`` writes to both): the words of an error raised over the text sent to the
  keyword routes;
- ``api.log``: the list's raw ``fields`` value, a tracked Wikipedia page's title (``<wiki>:<title>`` when its id is unknown)
  and the data folder's path.

The new lines say a length, a count or an id instead (``src/utils/log_typed_text.py``). The lines older versions wrote stay on
disk until something takes them out, so when the server starts (``logging_config.scrub_typed_logs_for_server``, after row
1237's pass) every one of these files and its rotations is rewritten without that text:

- a line in an old shape keeps its time, logger, level and the words before the typed text, which become
  ``(text removed, row 1241)``; each line the typed text spilled onto (a line break inside it) becomes that marker too, so the
  file keeps its line count;
- an error's record keeps its traceback's frames (file, line, code) and every other line of it (the error's words) becomes
  the marker, as row 1237 does for the old catch-all;
- every other line is kept byte for byte, and a line already in the new shape is never matched again.

The same file handling as row 1237's (``log_query_scrub``): a file is rewritten only when it holds such a line, under
``file_lock``, through a temp with the file's permissions, flushed and moved over it, so a file is either the old bytes or the
whole new ones; a marker beside the logs records each file's fingerprint once a pass finished; a file that could not be read or
rewritten, a link, a file with a second hard link, or a folder that could not be listed is named in :data:`STATE` ``left``,
the marker is not written, the next start tries again, ``/api/health`` shows it and the start writes a warning. Stated limit: a
copy of a log made elsewhere, or compressed by another program (the app's own rotation never compresses), is out of reach.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path

from src.utils.log_query_scrub import (
    MAX_FILE_BYTES,
    _api_logs,
    _fingerprint,
    _int,
    _lf_lines,
    _replace_keeping_mode,
    _sweep_own_temps,
)

#: The marker that says a pass finished (it names no text).
MARKER_NAME = ".logs-typed-text-removed.json"
#: The files this pass reads (each with its rotations ``<name>.1`` .. ``<name>.N``).
LOG_FILES = ("source_management_api.log", "source_manager.log", "duckduckgo.log", "api.keyword.log", "api.log")
REMOVED = b"(text removed, row 1241)"
#: The start's warnings about the data folder, as they are logged now: without the folder's path.
PERSISTENCE_SAID = (b"the data folder may not survive a restart; set OO_DATA_DIR to a persistent path before launching "
                    b"(the folder's path is left out of this log)")
SCOPE_SAID = (b"the data folder is not a folder of its own; an emergency wipe or a secure uninstall removes only the app's own "
              b"files there (the folder's path is left out of this log)")
LEFT_ASIDE_SAID = (b"the library in the default folder is the one opened, and another folder is recorded for this install; to use that "
                   b"one, set OO_DATA_DIR to it before starting the app (the folders' paths are left out of this log)")

_DATE = rb"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} - "
_RECORD_START = re.compile(rb"^" + _DATE + rb"[^\s]+ - (?:DEBUG|INFO|WARNING|ERROR|CRITICAL) - ")
_END = rb"\r?\n?\Z"
_LEN = rb"(?:none|length=\d+)"
_FIELDS = rb"fields=(?:\d+|\?)"
_CLASS_ONLY = rb"[A-Za-z_][\w.]*: its text is withheld" + _END  # log_failure's class-only head (``quotes_input``)
_IDS = rb"\[[\d, ]*\]"

#: (logger, levels, the words kept, the new shape that is never rewritten, "line" or "error"). The words kept are a literal
#: prefix of the message (a regex: the counts in it are numbers); what follows them is the typed text, unless it is the new shape.
_RULES: dict[str, list[tuple[bytes, bytes, bytes, bytes | None, str]]] = {
    "source_management_api.log": [
        (b"source_management_api", b"INFO", rb"List sources: ", rb"enabled=\w+ tags=" + _LEN + rb" langs=" + _LEN
         + rb" countries=" + _LEN + rb" types=" + _LEN + rb" q=" + _LEN + _END, "line"),
        (b"source_management_api", b"INFO", rb"Search sources: query=", _LEN + _END, "line"),
        (b"source_management_api", b"INFO", rb"Discover sources by topic: ", _LEN + _END, "line"),
        (b"source_management_api", b"INFO", rb"Add discovered sources: \d+ sources, group=", _LEN + _END, "line"),
        (b"source_management_api", b"INFO", rb"Create group request: ", _FIELDS + _END, "line"),
        (b"source_management_api", b"INFO", rb"Update group request: group_id=\d+, data=", _FIELDS + _END, "line"),
        (b"source_management_api", b"INFO", rb"Create tag-based group: ", rb"name " + _LEN + rb" with pattern " + _LEN + _END,
         "line"),
        (b"source_management_api", b"INFO", rb"Create metadata request: source_id=\d+, data=", _FIELDS + _END, "line"),
        (b"source_management_api", b"INFO", rb"Update metadata request: source_id=\d+, data=", _FIELDS + _END, "line"),
        (b"source_management_api", b"INFO", rb"Batch add tags: ", rb"n=\d+ to " + _IDS + _END, "line"),
        (b"source_management_api", b"INFO", rb"Batch remove tags: ", rb"n=\d+ from " + _IDS + _END, "line"),
        (b"source_management_api", b"INFO", rb"Create source request: ", _FIELDS + _END, "line"),
        (b"source_management_api", b"INFO", rb"Update source request: source_id=\d+, data=", _FIELDS + _END, "line"),
    ],
    "source_manager.log": [
        (b"source_manager", b"INFO", rb"Created new group: ", None, "line"),
        (b"source_manager", b"WARNING", rb"Group with name ", None, "line"),
        (b"source_manager", b"INFO", rb"Updated group: ", None, "line"),
        (b"source_manager", b"INFO", rb"Deleted group: ", None, "line"),
        (b"source_manager", b"INFO", rb"Added \d+ sources to group ", rb"\(ID: \d+\)" + _END, "line"),
        (b"source_manager", b"INFO", rb"Removed \d+ sources from group ", rb"\(ID: \d+\)" + _END, "line"),
        (b"source_manager", b"INFO", rb"Created tag-based group: ", None, "line"),
        (b"source_manager", b"INFO", rb"Updated tag-based group ", rb"\(ID: \d+\): new pattern " + _LEN + _END, "line"),
        (b"source_manager", b"INFO", rb"Added tags ", rb"\(n=\d+\) to \d+ sources" + _END, "line"),
        (b"source_manager", b"INFO", rb"Removed tags ", rb"\(n=\d+\) from \d+ sources" + _END, "line"),
        (b"source_manager", b"INFO", rb"Created new source: ", None, "line"),
        (b"source_manager", b"INFO", rb"Updated source: ", None, "line"),
        (b"source_manager", b"INFO", rb"Deleted source: ", None, "line"),
        (b"source_manager", b"INFO", rb"Added source ", rb"\(ID: \d+\) to \d+ groups" + _END, "line"),
        (b"source_manager", b"INFO", rb"Removed source ", rb"\(ID: \d+\) from \d+ groups" + _END, "line"),
        (b"source_manager", b"WARNING", rb"Source with domain ", None, "line"),
        (b"source_manager", b"INFO", rb"Exported \d+ sources to ", rb"a file" + _END, "line"),
    ],
    "duckduckgo.log": [
        (b"duckduckgo", b"INFO", rb"Searching DuckDuckGo for: ", None, "line"),
        (b"duckduckgo", b"INFO", rb"Found \d+ results for query: ", None, "line"),
        (b"duckduckgo", b"INFO", rb"Discovered \d+ sources for topic: ", None, "line"),
        (b"duckduckgo", b"INFO", rb"Discovered \d+ potential RSS feeds for ", None, "line"),
        (b"duckduckgo", b"INFO", rb"Valid RSS feed found: ", None, "line"),
        (b"duckduckgo", b"INFO", rb"Found RSS feed for ", None, "line"),  # now "Found an RSS feed for a source (i of n)"
        (b"duckduckgo", b"WARNING", rb"No RSS feed found for ", rb"a source(?: \(\d+ of \d+\))?" + _END, "line"),
        (b"duckduckgo", b"ERROR", rb"Unexpected error discovering sources for topic ", None, "error"),
        (b"duckduckgo", b"ERROR", rb"Unexpected error discovering RSS feeds for ", None, "error"),
        (b"duckduckgo", b"INFO", rb"Ethical fetch refused or failed for ", None, "error"),
        (b"duckduckgo", b"ERROR", rb"DuckDuckGo search failed: ", _CLASS_ONLY, "error"),
    ],
}
_KEYWORD_ERRORS = [
    (b"api.keyword", b"ERROR", rb"Error " + words + rb": ", _CLASS_ONLY, "error")
    for words in (rb"extracting keywords", rb"extracting article keywords", rb"categorizing keywords", rb"getting top keywords",
                  rb"extracting key phrases", rb"getting keyword statistics", rb"processing text", rb"getting word frequencies")
]
_RULES["api.keyword.log"] = list(_KEYWORD_ERRORS)
_RULES["api.log"] = [
    *_KEYWORD_ERRORS,
    (b"api", b"INFO", rb"List sources request \(limit=\S* offset=\S* fields=", _LEN + rb"\)" + _END, "line"),
    (b"api.wiki", b"INFO", rb"the wiki lane has no database file yet; ", rb"a page \(" + _LEN + rb"\) was not pinned" + _END, "line"),
    (b"api.wiki", b"WARNING", rb"could not pin ", rb"a page \(" + _LEN + rb"\) to the HOT tier: " + _CLASS_ONLY, "error"),
    (b"api.unlock", b"INFO", rb"data location recorded: ", None, "line"),
    (b"api", b"WARNING", rb"data-dir persistence: ", re.escape(PERSISTENCE_SAID) + _END, "line"),
    (b"api", b"WARNING", rb"data folder: ", rb"(?:" + re.escape(SCOPE_SAID) + rb"|" + re.escape(LEFT_ASIDE_SAID) + rb")" + _END, "line"),
]

_COMPILED: dict[str, list[tuple[re.Pattern[bytes], str]]] = {
    name: [
        (re.compile(rb"^(" + _DATE + re.escape(logger) + rb" - (?:" + levels + rb") - " + kept + rb")"
                    + rb"(?!" + re.escape(REMOVED) + _END + (rb"|" + new if new else b"") + rb")"), kind)
        for logger, levels, kept, new, kind in rules
    ]
    for name, rules in _RULES.items()
}
#: Traceback lines that carry no error text (row 1237's list, and this pass's marker).
_FRAME_FILE = re.compile(rb'^([ \t]+)File "[^"\n]*", line \d+(?:, in [^\s]+)?\r?\n?\Z')
_FRAME = re.compile(
    rb"^(?:[ \t]+[\^~]+[ \t]*\r?\n?\Z|Traceback \(most recent call last\):\r?\n?\Z"
    rb"|During handling of the above exception, another exception occurred:\r?\n?\Z"
    rb"|The above exception was the direct cause of the following exception:\r?\n?\Z"
    rb"|\[parameters: removed \(row 1237\)\]|\(error text removed, row 1237\)|" + re.escape(REMOVED) + rb")"
)

#: What the last run found: ``{"done": bool, "files": int, "rewritten": int, "lines": int, "left": [names]}``.
STATE: dict = {"done": None, "files": 0, "rewritten": 0, "lines": 0, "left": []}


def scrubbed(data: bytes, name: str) -> tuple[bytes, int]:
    """``data`` (the log ``name`` or one of its rotations) with every line that carries typed text rewritten (see the module);
    the number of lines rewritten. Lines are split on LF only, so a carriage return in the text stays inside its record."""
    rules = _COMPILED.get(name, [])
    if not rules:
        return data, 0
    out = bytearray()
    n = 0
    record = ""  # "line" (each spilled line is typed text), "error" (keep frames only) or "" (keep)
    frame_indent = 0
    for line in _lf_lines(data):
        end = b"\r\n" if line.endswith(b"\r\n") else (b"\n" if line.endswith(b"\n") else b"")
        if _RECORD_START.match(line):
            record = ""
            frame_indent = 0
            for rx, kind in rules:
                m = rx.match(line)
                if m:
                    out += m.group(1) + REMOVED + end
                    n += 1
                    record = kind
                    break
            else:
                out += line
            continue
        if record == "line":
            out += REMOVED + end  # the rest of a value that held a line break: the same record, its line kept as a marker
            n += 1
            continue
        if record == "error":
            f = _FRAME_FILE.match(line)
            if f:
                frame_indent = len(f.group(1))
                out += line
                continue
            indent = len(line) - len(line.lstrip(b" \t"))
            if frame_indent and line.strip() and indent > frame_indent:
                out += line  # a frame's source line (and its caret markers)
                continue
            frame_indent = 0
            if line.strip() and not _FRAME.match(line):
                out += REMOVED + end
                n += 1
                continue
        out += line
    if data.endswith(b"\n") and not out.endswith(b"\n"):
        out += b"\n"
    return bytes(out), n


def scrub_typed_logs(folder: Path) -> dict:
    """Rewrite each of :data:`LOG_FILES` and its rotations in ``folder`` (see the module). Never raises; updates and returns
    :data:`STATE`."""
    try:
        return _scrub(folder)
    except Exception:  # noqa: BLE001 - start-up goes on; nothing is claimed
        STATE.update(done=False, files=0, rewritten=0, lines=0, left=list(LOG_FILES))
        return STATE


def _scrub(folder: Path) -> dict:
    marker = folder / MARKER_NAME
    try:
        old = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        old = None
    if not isinstance(old, dict):
        old = {}
    seen = old.get("seen")
    if not isinstance(seen, dict):
        seen = {}
    clean = [v for v in seen.values() if isinstance(v, list)]
    read = rewritten = lines = 0
    left: list[str] = []
    after: dict[str, list[int]] = {}
    exists = False
    for base in LOG_FILES:
        files, base_left, there = _api_logs(folder, base)
        exists = exists or there
        left += [x for x in base_left if x not in left]
        for path, st in files:
            r, w, k = _one(path, st, base, clean, after, folder)
            if r < 0:
                left.append(path.name)
                continue
            read += r
            rewritten += w
            lines += k
    done = not left
    if done and exists and (read or after != seen):
        with contextlib.suppress(Exception):  # the work is done; without the marker the next start reads the files again
            from src.safety.file_lock import atomic_replace

            atomic_replace(marker, json.dumps({
                "row": 1241, "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "rewritten_total": _int(old.get("rewritten_total")) + rewritten,
                "lines_total": _int(old.get("lines_total")) + lines, "seen": after,
            }))
    STATE.update(done=done, files=read, rewritten=rewritten, lines=lines, left=left)
    return STATE


def _one(path: Path, st: os.stat_result, base: str, clean: list, after: dict, folder: Path) -> tuple[int, int, int]:
    """One file: (read, rewritten, lines); read is -1 when the file could not be read or rewritten (it is then named)."""
    if _fingerprint(st) in clean:  # read clean before, under this name or another (a rotation renames)
        after[path.name] = _fingerprint(st)
        return 0, 0, 0
    try:
        from src.safety.file_lock import file_lock

        if st.st_size > MAX_FILE_BYTES:
            raise OSError("larger than a rotation of this log ever was")  # never read whole into memory; named
        with file_lock(path, create_folder=False):
            _sweep_own_temps(folder, path.name)  # under the lock: never another start's temp in flight
            with path.open("rb") as fh:
                data = fh.read(MAX_FILE_BYTES + 1)
                seen_now = os.fstat(fh.fileno())
            if len(data) != seen_now.st_size:
                raise OSError("the file changed while it was read")  # another writer: read again next start
            new, n = scrubbed(data, base)
            if n and (new.count(b"\n") != data.count(b"\n") or scrubbed(new, base)[1]):
                raise OSError("the rewrite did not check out")  # never replaced; named, tried again next start
            if n:
                _replace_keeping_mode(path, new, stat.S_IMODE(seen_now.st_mode))
                after[path.name] = _fingerprint(path.stat())
                return 1, 1, n
            after[path.name] = _fingerprint(seen_now)
            return 1, 0, 0
    except Exception:  # noqa: BLE001 - a file that cannot be rewritten is named, never claimed
        return -1, 0, 0
