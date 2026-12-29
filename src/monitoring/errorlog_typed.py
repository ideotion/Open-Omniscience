"""Rows 1647 and 1241: past typed text out of the error log (``data/app_errors.jsonl``).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Up to 0.7.1 some records named what a person typed or chose: the words of a search (the search box, the Wikipedia dump's index),
a Wikipedia page's title, a PDF's file name and path, a chosen export or backup folder. The new records say a length or an id
(``src/utils/log_typed_text.py``). Records older versions wrote stay in the file, and in a backup made from it, until something
takes them out: :func:`without_typed_text` does, in the file at every start (``errorlog.tidy_records``) and in whatever is read
from it (``errorlog.recent_errors``), so an archive made before the file was cleaned has none of it either.

The records that also went to the ``audit`` logs before 0.7.1 (row 1241's shapes, and row 1237's request lines and bound values)
are in this file too, when they were a warning or an error: the same rules are applied to them here, never a second list.

A record that matches keeps its time, logger, level and the words before the typed text; what follows becomes
``(text removed, row 1647)``, or row 1241's marker for its own shapes. Its traceback keeps the frames (file, line, code) and every
other line becomes the marker, because an error's words can quote the text. What the summary counts by those words (a locked
database, an interrupted statement) is kept as the fields a new record carries. A record without such text is not changed, and a
changed one never changes again.

A folder or a file outside the app's own (an import's, a backup's) loses its name in every record, new ones too, whoever wrote the
sentence (:func:`without_paths`); the app's folder and the data folder are written ``<app>`` and ``<data>``.

Stated limits: a name written without its folder stays (a backup's label); a path written directly after ``[``, ``<`` or ``:``, as only other
programs' sentences do, stays; a source's domain stays, it is what the log is for; a copy of the file made elsewhere is out of reach.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Any

from src.utils.log_query_scrub import _scrubbed as _without_query_text
from src.utils.log_typed_scrub import _COMPILED, _FRAME, _FRAME_FILE, scrubbed

REMOVED = "(text removed, row 1647)"

#: The start of an absolute path: POSIX, ``~/``, a Windows drive, a share. Not the path of an address (``https://x/y``, ``url: /y``), of a
#: request (``GET /api/x``) or a closing tag.
_PATH_AT = re.compile(
    r"(?<![\w./\\:~*<>\[}-])(?<!GET )(?<!PUT )(?<!POST )(?<!HEAD )(?<!PATCH )(?<!DELETE )(?<!OPTIONS )(?<!url: )"
    r"(?:~?/(?=[^\s/])|//(?=[^\s/])|[A-Za-z]:(?:/(?!/)|\\)|\\\\(?:\\\\)?(?=[^\s\\]))"
)
_QUOTES = "'\"`"
#: What an app's sentence says after an unquoted path, so the reason stays. A path in other words is taken out up to the end of its line,
#: because a folder's name can hold any word: a longer list keeps more of the reason, a shorter one never leaves a name.
_AFTER = (
    " is not a folder", " exists but is not a folder", " is not a file", " is not writable.", " could not be read", " is empty (a creation",
    " shrank while being backed up", " changed size while being backed up", " already exists", " overlaps the live data directory",
    ". Free up space", ". Nothing was changed", " is not connected", ": needs ", " is a link", ": Permission denied", ": No such file",
)


def _own_roots() -> list[tuple[str, str]]:
    """The app's folder and the data folder as they stand in a text, each with the word that replaces it: their files are the app's
    own, and a failure on one is unreadable without its name."""
    from src.paths import data_dir_path, repo_root

    out = []
    for read, word in ((data_dir_path, "<data>"), (repo_root, "<app>")):
        try:
            root = str(read()).rstrip("/\\")
        except Exception:  # noqa: BLE001 - no such folder to name: every path is then taken out
            continue
        if len(root) > 3:
            out += [(root, word), (root.replace("\\", "\\\\"), word)]
    return out


def _path_ends(line: str, start: int) -> int:
    """Where the path that starts at ``start`` in ``line`` ends: its closing quote, the words an app's sentence goes on with, or the end."""
    quote = line[start - 1] if start and line[start - 1] in _QUOTES else ""
    at = line.find(quote, start) if quote else -1
    while at >= 0:
        if line[at - 1] != "\\" and not line[at + 1:at + 2].isalnum():   # an apostrophe in a name does not end it
            return at
        at = line.find(quote, at + 1)
    return min((i for i in (line.find(x, start) for x in _AFTER) if i >= 0), default=len(line))


def without_paths(text: str) -> str:
    """``text`` (a message or a traceback) without the folders and files outside the app's own that it names: an import's or a
    backup's chosen folder, whoever wrote the sentence, the app or the operating system. Frames are left as they are. The time it
    takes grows with the length of the text only."""
    if not _PATH_AT.search(text):
        return text
    roots = _own_roots()
    out = []
    for line, frame in _with_frames(text):
        if not frame and _PATH_AT.search(line):
            for root, word in roots:
                line = re.sub(re.escape(root) + r"(?=[\\/'\"`:,;)\s]|$)", word, line)
            done, at = [], 0
            while (m := _PATH_AT.search(line, at)) is not None:
                done += [line[at:m.start()], REMOVED]
                at = _path_ends(line, m.start())
            line = "".join([*done, line[at:]])
        out.append(line)
    return "\n".join(out)


_LENGTH = r"(?:none|length=\d+)"
_CLASS = r": [A-Za-z_][\w.]*: its text is withheld"  # what follows the new words: the error's class only (``log_failure(quotes_input=True)``)
_PAGE = rf"tracked page \d+{_CLASS}"
_FILE = rf"a file \(name {_LENGTH}\){_CLASS}"
_TITLE = rf"a page of [\w-]+ \(title {_LENGTH}\){_CLASS}"
_FOLDER = rf"the chosen folder{_CLASS}"
_URL_WORDS = r"Error (?:canonicalizing URL|extracting domain from|getting base URL from) "  # a new line's address is masked (``failure_url``)
#: (logger, the words kept, the new shape that is never rewritten). The words kept are literal; every version from 0.2.0 on wrote them.
_RULES: tuple[tuple[str, str, str | None], ...] = (
    ("src.api.search_omni", r"omni (?:dump|lane|fts) search failed for ", None),
    ("src.wiki.dump_index", r"dump FTS search failed for ", None),
    ("src.wiki.dumpread", r"dump block read failed for ", rf"{_TITLE}|[\w-]+ at offset \d+: "),
    ("src.wiki.corpus", r"corpus sync failed for ", _PAGE),
    ("src.wiki.corpus", r"dump corpus ingest failed for ", _TITLE),
    ("src.wiki.track", r"(?:category fetch|revision-text fetch|latest-text refresh|corpus sync|wiki tracking) failed for ", _PAGE),
    ("src.wiki.track", r"(?:compare|ORES scoring) failed for ", rf"tracked page \d+ rev \d+{_CLASS}"),
    ("versioned.pipeline", r"(?:fetching|storing) ", rf"entity \d+ (?:failed|was cut by the network kill switch)[^\n]*?{_CLASS}"),
    ("src.ingest.pdf_import", r"pdf import failed (?:for|reading) ", _FILE),
    ("src.backup.export_folder", r"export folder: could not record the request in ", r"the chosen folder"),
    ("src.backup.export_summary", r"export summary: could not write \S+ in ", r"the chosen folder"),
    ("src.backup.export_folder", r"export folder: the request record in ", r"the chosen folder is a link"),
    ("src.utils.url_utils", rf"{_URL_WORDS}(?=\S*//(?!\*\*\*@)[^/\s]*@)", None),
    ("src.utils.url_utils", rf"{_URL_WORDS}\S*?\?", r"\S*\*\*\*"),
    ("src.backup.folder_backup", r"export summary: not rewritten after the copy into ", r"the chosen folder"),
)
_MATCH = tuple(
    (logger, re.compile(rf"({kept})(?!{re.escape(REMOVED)}\Z" + (rf"|{new}" if new else "") + ")"))
    for logger, kept, new in _RULES
)
#: Two shapes began with the page's title: the whole message goes. The lane's own error quoted it (its new words name an entity's id).
_ROLLBACK = re.compile(r": the (?:savepoint rollback failed after a failure|failure the savepoint rollback followed)(?::|\Z)")
_LANE_LOST = "; then the savepoint rollback failed: "
_LANE_LOST_NEW = re.compile(r"LaneTransactionLost: entity \d+: \w+; then the savepoint rollback failed: ")
#: Words of an error that quote a page's title or a search, in any logger's record: an identity refused, a request's address with its
#: page (a failed connection quotes it), the search engine's complaint about a word.
_QUOTING = re.compile(r"not a wiki lane external id: |[?&](?:titles|q)=(?!\*\*\*)|\bfts5: ")

#: Records of a route or of the page, which hold an address, not a folder; they have rules of their own.
_NOT_WORDS = frozenset({"http", "frontend", "slowapi"})

#: How much of the end of a traceback a record has kept in every version.
_TAIL_CHARS = 1500
_SECRET_GONE = "***redacted***"   # secret_scrub's own marker: that something was taken out there stays said

#: The one header the ``audit`` rules read: their lines begin with a time, a logger and a level.
_HEAD_TIME = "2000-01-01 00:00:00"


def _with_frames(text: str) -> Iterator[tuple[str, bool]]:
    """Each line of ``text`` and whether it is a frame's (file, line, code) or a fixed sentence of a traceback."""
    indent = 0
    for line in text.split("\n"):
        data = line.encode("utf-8", "surrogatepass")
        f = _FRAME_FILE.match(data)
        if f:
            indent = len(f.group(1))
        elif not (indent and line.strip() and len(line) - len(line.lstrip(" \t")) > indent):
            indent = 0
        yield line, bool(indent) or bool(_FRAME.match(data))


def frames_only(traceback: str) -> str:
    """``traceback`` with every line that is not a frame (file, line, code) or a fixed sentence replaced by the marker. The text is a
    tail cut at a length, so its first line can be the end of any line: it is kept only when it reads as a whole frame."""
    return "\n".join(x if frame or not x.strip() or x == REMOVED else REMOVED for x, frame in _with_frames(traceback))


def _quotes_text(text: str) -> bool:
    """Whether ``text`` holds an error's words that quote a page's title or a search, whichever logger wrote it."""
    return bool(_QUOTING.search(text)) or (_LANE_LOST in text and not _LANE_LOST_NEW.search(text))


def _message(logger: str, level: str, message: str) -> str:
    """``message`` without typed text."""
    for name, rule in _MATCH:
        if name == logger:
            m = rule.match(message)
            if m:
                return m.group(1) + REMOVED
    if logger == "versioned.pipeline" and _ROLLBACK.search(message):
        return f"the savepoint rollback of a page's store failed {REMOVED}"
    if _quotes_text(message):
        return f"{message.split(': ', 1)[0]}: {REMOVED}"
    head = f"{_HEAD_TIME} - {logger} - {level} - "
    if " " in logger or "\n" in logger:
        return message
    data = (head + message).encode("utf-8", "surrogatepass")
    new, _ = _without_query_text(data)
    for name in _COMPILED:
        new, n = scrubbed(new, name)
        if n:
            break
    if new == data:
        return message
    text = new.decode("utf-8", "surrogatepass")
    return text[len(head):] if text.startswith(head) else REMOVED


def without_names(entry: dict[str, Any]) -> dict[str, Any]:
    """``entry`` without the folders and files a person chose (:func:`without_paths`): the same object when it names none. Asked when a
    record is written, and again when it is read or tidied."""
    if not isinstance(entry.get("logger"), str) or entry["logger"] in _NOT_WORDS:
        return entry
    new = {k: without_paths(entry[k]) for k in ("message", "traceback_tail") if isinstance(entry.get(k), str)}
    return {**entry, **new} if any(entry[k] != v for k, v in new.items()) else entry


def without_typed_text(entry: dict[str, Any], flags: Callable[[str, str], dict[str, bool]]) -> dict[str, Any]:
    """``entry`` (a journal record) without what a person typed: the same object when it holds none. ``flags`` is the journal's own
    reader of the words a summary counts, asked before they go."""
    ruled = _without_rules_text(entry, flags)
    tail = ruled.get("traceback_tail")
    if isinstance(tail, str) and len(tail) == _TAIL_CHARS and ruled.get("logger") not in _NOT_WORDS:
        # it was cut there: its first line can start inside a folder's name, where nothing tells a path any more
        first, more, rest = tail.partition("\n")
        if first.strip() and not first.startswith(REMOVED) and not next(_with_frames(first))[1]:
            ruled = {**ruled, "traceback_tail": REMOVED + (f" {_SECRET_GONE}" if _SECRET_GONE in first else "") + more + rest}
    new = without_names(ruled)
    if new is entry or not isinstance(entry.get("message"), str):
        return new
    tail = entry.get("traceback_tail")
    return {**new, **{k: v for k, v in flags(entry["message"], tail if isinstance(tail, str) else "").items() if k not in new}}


def _without_rules_text(entry: dict[str, Any], flags: Callable[[str, str], dict[str, bool]]) -> dict[str, Any]:
    """``entry`` after the rules that know a logger's words, which are asked before a path in those words is taken out."""
    logger, message = entry.get("logger"), entry.get("message")
    if not isinstance(logger, str) or not isinstance(message, str):
        return entry
    tail = entry.get("traceback_tail")
    tail = tail if isinstance(tail, str) else ""
    new = _message(logger, str(entry.get("level") or ""), message)
    if new == message and _quotes_text(tail):
        return {**entry, "traceback_tail": frames_only(tail), **{k: v for k, v in flags(message, tail).items() if k not in entry}}
    if new == message:
        # a statement's bound values, in whatever record they stand (row 1237's rule)
        bound = _without_query_text(tail.encode("utf-8", "surrogatepass"))[0].decode("utf-8", "surrogatepass") if tail else tail
        return entry if bound == tail else {**entry, "traceback_tail": bound}
    out = {**entry, "message": new, **{k: v for k, v in flags(message, tail).items() if k not in entry}}
    if tail:
        out["traceback_tail"] = frames_only(tail)
    return out
