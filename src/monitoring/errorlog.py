"""
Rolling application error log — the debugging half of the diagnostics channel.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Maintainer-ruled (2026-06-10): the operator clicks through the app, downloads
ONE debug bundle and hands it over — it must contain what a developer needs to
diagnose remotely. Warnings and errors are the heart of that, so a process-wide
logging handler appends every WARNING+ record (logger, message, traceback tail)
to ``data/app_errors.jsonl``, bounded by trimming to the newest _CAP lines.

Honesty/safety: local file, exported only when the operator clicks; the handler
must NEVER raise (a broken log must not break the app).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sys
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.monitoring.errorlog_typed import (
    frames_only,
    without_names,
    without_paths,
    without_typed_text,
)
from src.monitoring.request_label import (
    OTHER_METHOD,
    PATH_WITHHELD,
    STANDARD_METHODS,
    UNMATCHED_ROUTE,
    safe_method,
)
from src.monitoring.secret_scrub import (
    TRACEBACK_ATTRIBUTE,
    protect_handlers,
    record_traceback,
    scrubbed,
)
from src.paths import data_dir_path, erased_folder_of
from src.safety.file_lock import atomic_replace, file_lock, locked_append

_LOG = logging.getLogger(__name__)

_CAP = 2000  # newest records kept; the file is trimmed when it doubles that
_LOCK = threading.Lock()
#: How long a record waits for the journal's lock before it goes to stderr instead (R802 read: never an unbounded wait).
_LOCK_WAIT_S = 5.0
_installed = False

# An HTTP error RESPONSE (status >= 400) returned to the client — the "not found",
# "internal error", etc. the UI actually saw. These are NOT necessarily app faults
# (a 404/409/400 is often the correct answer), so they get their OWN level kept OUT
# of _PROBLEM_LEVELS: recording them makes "every error code is in the diagnostic
# log" literally true WITHOUT muddying the problem/lock-error counts. Captured by
# the request middleware, which is the one place that sees the final status code for
# EVERY response — including a 404 on an unmatched route, which logs nothing today.
_HTTP_LEVEL = "HTTP"
# Throttle identical (method, path, status) records so a polling loop hammering one
# failing endpoint (or every poll hitting the locked-503 gate) cannot flood the
# capped log and evict real signal. Distinct errors are still all captured.
_HTTP_THROTTLE_S = 10.0
_HTTP_KEYS_CAP = 1024
_http_last: dict[tuple[str, str, int], float] = {}

# A session-start marker level. The rolling log is append-only and the data dir
# survives reinstalls, so a bundle can show errors from a PAST session that are
# now stale (field test 2026-06-22: a 2026-06-22 bundle showed only 2026-06-17
# lock errors — the gate fix had already stopped them, but with no session
# boundary the maintainer read them as live). A BOOT marker on every install()
# makes the boundary explicit: "newest error before the latest boot ⇒ no errors
# THIS session" is then distinguishable from "logging is broken (no records)".
_BOOT_LEVEL = "BOOT"
# A FRONTEND (browser) error the UI captured via window.onerror /
# unhandledrejection / a failed fetch (recursive-augmentation log #1). Kept on its
# OWN level so it rides the debug bundle + the this-session boundary WITHOUT muddying
# the backend problem counts — a JS error is a real fault, but a client-side one.
_FRONTEND_LEVEL = "FRONTEND"
# Throttle identical frontend errors (same kind+message+source) so a tight render
# loop throwing every frame cannot flood the capped log.
_FRONTEND_THROTTLE_S = 5.0
_FRONTEND_KEYS_CAP = 512
_frontend_last: dict[tuple[str, str, str], float] = {}
# Levels that count as a real (BACKEND) problem (BOOT/INFO/HTTP/FRONTEND markers do not).
_PROBLEM_LEVELS = {"WARNING", "ERROR", "CRITICAL"}

# S5 item 1 (field-feedback 2026-07-23) + the 2026-07-26 hardware-diagnostics batch:
# htmldate.meta.reset_caches() (reached via trafilatura's own reset_caches(), which
# src/scheduler/hygiene.py calls at EVERY pass boundary) hits an AttributeError on
# charset_normalizer's functions in the installed version pin and logs it as an ERROR
# every single time -- measured 85 of 93 "problems" on one field session, and,
# independently, live-confirmed printing to the CONSOLE on a fresh install (25 repeated
# lines) despite the 2026-07-23 fix, because that fix only filtered this app's OWN
# JSONL handler, never the source logger -- so the noise still reached every OTHER
# handler on the chain (console, uvicorn's, Python's own last-resort stderr fallback).
# A second, structurally identical noise source was independently found the same day:
# trafilatura.metadata's "error in JSON metadata extraction" (58% of one field
# instance's 300-record error-log sample). Both are fixed with ONE mechanism, applied
# at the LOGGER level (not the handler level) so the record is dropped before it can
# reach ANY handler in the process -- never a blanket suppression of either logger:
# only this ONE known-benign message class per logger is dropped; any other message
# from either logger (e.g. a genuine import failure) still counts as a problem and
# still reaches the console.
_HTMLDATE_NOISE_LOGGER = "htmldate.meta"
_HTMLDATE_NOISE_MESSAGE = "impossible to clear cache for function"
_TRAFILATURA_NOISE_LOGGER = "trafilatura.metadata"
_TRAFILATURA_NOISE_MESSAGE = "error in JSON metadata extraction"
_THIRD_PARTY_NOISE_RULES: dict[str, str] = {
    _HTMLDATE_NOISE_LOGGER: _HTMLDATE_NOISE_MESSAGE,
    _TRAFILATURA_NOISE_LOGGER: _TRAFILATURA_NOISE_MESSAGE,
}


class _ThirdPartyCacheNoiseFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D102
        needle = _THIRD_PARTY_NOISE_RULES.get(record.name)
        if needle is None:
            return True
        try:
            return needle not in record.getMessage()
        except Exception:  # noqa: BLE001 - never let the filter itself break logging
            return True


def _log_path() -> Path:
    # R802 (1): never ``data_dir()``, which makes a missing folder again. The journal writes into the data folder only while it is there.
    return data_dir_path() / "app_errors.jsonl"


def latch_for_erase(folder: Path) -> None:
    """R802 (2): latch ``folder`` (``src.paths.latch_erased``) while holding the journal's lock, so a record being written when the erase
    starts finishes and lets its file and its lock file go first, and every later one goes to stderr. Waits at most two seconds for that
    record (one stuck behind another server's lock); the latch is set either way, and nothing after it can make the folder again."""
    from src.paths import latch_erased

    got = False
    if not getattr(_IN_APPEND, "busy", False):  # never wait on this thread's own record
        got = _LOCK.acquire(timeout=2.0)
    try:
        latch_erased(folder)
    finally:
        if got:
            _LOCK.release()


def _to_stderr(entry: dict) -> None:
    """R802 (1): where a record goes when the data folder is not there (removed, or erased in this process): stderr only, never a file
    that would make the folder again. Stderr may be kept by a launcher in a file outside the erased folder, so the record's TEXT never
    goes there (a message can carry what the scrub did not recognise, a traceback a path): only when it was, its level and logger, and
    an HTTP record's status and method, each a value the app chose. The text was meant for the journal, and the journal is gone."""
    try:
        # Each field by its own name (never a loop over the record's keys): the message and the traceback are never read here.
        fields = (("at", entry.get("at")), ("level", entry.get("level")), ("logger", entry.get("logger")),
                  ("status", entry.get("status")), ("method", entry.get("method")), ("kind", entry.get("kind")))
        short = {name: str(value)[:120] for name, value in fields if value is not None}
        sys.stderr.write("app error journal (no data folder; the record's text is not kept): " + json.dumps(short, ensure_ascii=False)
                         + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001, S110 - the log must never break the app
        pass


def _trim(path: Path) -> None:
    """Keep the newest ``_CAP`` lines: written to a temp beside the file and moved over it, never truncated in place (R175), under the file's cross-process
    lock (R176) so an append by another server cannot land between the read and the swap.

    An in-place ``write_text`` empties the file first, so a crash inside it (the thing this journal exists to survive) left no journal. The temp is named for
    the process and the thread, so two writers never share one; one a killed process left behind is swept when its process no longer runs."""
    with file_lock(path, create_folder=False):
        lines = path.read_text(encoding="utf-8").splitlines()[-_CAP:]
        # row 1063: one try; a trim refused by a program holding the journal waits for the next one, never stalls the logging thread
        atomic_replace(path, "\n".join(lines) + "\n", newline="\n", replace_retry_s=0.0)  # LF on every OS: the kept lines are the bytes they were (row 109)


_IN_APPEND = threading.local()


def _append(entry: dict) -> None:
    """Append one record to the rolling log, trimmed + best-effort (never raises).

    A record raised on the thread that is ALREADY inside this function is held until that call has let go of the lock and then written. The garbage
    collector can run at any allocation inside the locked section (the trim's directory listing is one), and a finalizer it runs may log (SQLAlchemy
    reports a connection that was collected unreturned): that record reached ``_append`` again on the same thread, which waited for the lock the thread
    itself held, for ever. A full-suite run of 17 Oct stood in this for 20 minutes (stack: /mnt/project-files/rc-diagnostics/errorlog-selfdeadlock-stack-2026-10-17.txt)."""
    if getattr(_IN_APPEND, "busy", False):
        _IN_APPEND.pending.append(entry)
        return
    _IN_APPEND.busy, _IN_APPEND.pending = True, []
    try:
        line = json.dumps(entry, ensure_ascii=False)
        if erased_folder_of(_log_path()):
            _to_stderr(entry)  # R802: latched; nothing to wait on the lock for (a stuck journal write never holds a record back)
            return
        if not _LOCK.acquire(timeout=_LOCK_WAIT_S):
            _to_stderr(entry)  # a record is never lost, nor a thread held, behind a journal write that does not end
            return
        with contextlib.ExitStack() as _held:
            _held.callback(_LOCK.release)
            path = _log_path()
            # R802: never into a folder an erase in this process has started on, and never making a missing one (nor its lock file).
            if erased_folder_of(path) or not path.parent.is_dir():
                _to_stderr(entry)
                return
            try:
                locked_append(path, line + "\n", newline="\n", create_folder=False)  # one JSONL shape on every OS, so a trim keeps the bytes
            except OSError:
                _to_stderr(entry)  # the folder went between the look and the write, or an erase latched it
                return
            # Bounded by construction: trim once the file doubles the cap.
            if path.stat().st_size > 512 * 1024:
                _trim(path)
    except Exception:  # noqa: BLE001, S110 - the log must never break the app
        pass
    finally:
        held, _IN_APPEND.pending, _IN_APPEND.busy = _IN_APPEND.pending, [], False
        # Written here and not after the ``finally``: an exception that is not an ``Exception`` (an interrupt) leaves the ``try`` by this path, and a loop below it
        # would never run, dropping the records the finalizer logged while the lock was held.
        for later in held:
            _append(later)


@contextlib.contextmanager
def _marked() -> Iterator[None]:
    """Mark this thread as inside the journal lock for the body, so a record a garbage-collector finalizer logs there is held (as in ``_append``) and written
    after the lock has been let go, not waited for. Use it as ``with _marked(), _LOCK:`` so the held records are written once ``_LOCK`` is free. Not an RLock
    on purpose: a record written in the middle of a dict change or a trim would run on half-changed state."""
    nested = getattr(_IN_APPEND, "busy", False)
    try:
        if not nested:
            _IN_APPEND.busy, _IN_APPEND.pending = True, []
        yield
    finally:
        if not nested:
            held, _IN_APPEND.pending, _IN_APPEND.busy = _IN_APPEND.pending, [], False
            for later in held:
                _append(later)


def _tidied(value: Any, clean: Callable[[str], str], kept: frozenset[str] = frozenset()) -> Any:
    """``value`` with every string in it passed through ``clean``, but for the fields named in ``kept``."""
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {k: v if k in kept else _tidied(v, clean) for k, v in value.items()}
    return [_tidied(v, clean) for v in value] if isinstance(value, list) else value


def _tidied_line(line: str, clean: Callable[[str], str]) -> str:
    """One line of the journal under the current record rules: the same bytes when nothing in it changes."""
    try:
        entry = json.loads(line)
        kept = _STRUCTURAL_FIELDS
        if isinstance(entry, dict) and entry.get("path_kind") == "route":
            kept |= {"method", "path"}
        new = _tidied(_without_typed(entry) if isinstance(entry, dict) else entry, clean, kept)
        if new == entry:
            return line
        out = json.dumps(new, ensure_ascii=False)
        try:
            out.encode("utf-8")
        except UnicodeEncodeError:
            out = json.dumps(new)
        return out
    except Exception:  # noqa: BLE001 - not a record this can read: the text it is
        return clean(line)


def tidy_records() -> int | None:
    """Apply the current rules for what a record may hold (the passwords of stored addresses; row 1647: what a person typed) to the lines already on disk, and return how many changed, or ``None`` when
    the journal could not be read or rewritten: it is left whole and the next start tries again. Called by the startup upkeep once the
    store is open; a run that changes nothing costs one read of a file :func:`_append` keeps bounded. Every line that does not change
    keeps its bytes. The count is logged, never a value."""
    changed = 0
    try:
        from src.monitoring.secret_scrub import without_proxy_secrets
        from src.safety.settings import load_settings

        load_settings()  # what the stored addresses carry is held from here on
        clean = without_proxy_secrets()
        path = _log_path()
        if not path.is_file():
            return 0
        with _marked():
            if not _LOCK.acquire(timeout=_LOCK_WAIT_S):
                return None
            with contextlib.ExitStack() as held:
                held.callback(_LOCK.release)
                if erased_folder_of(path):
                    return None
                with file_lock(path, create_folder=False):
                    before = path.read_bytes().decode("utf-8", "surrogateescape").split("\n")
                    after = [_tidied_line(line, clean) for line in before]
                    changed = sum(a != b for a, b in zip(before, after, strict=True))
                    if changed:
                        atomic_replace(path, "\n".join(after).encode("utf-8", "surrogateescape"))
    except Exception as exc:  # noqa: BLE001 - a log that cannot be tidied must not stop the start; the class only, never its words
        _LOG.warning("the error log could not be tidied (%s); the next start tries again", type(exc).__name__)
        return None
    if changed:
        _LOG.warning("%d record(s) of the error log were tidied", changed)
    return changed


def _flags(message: str, traceback_tail: str) -> dict[str, bool]:
    """What the summary counts a record for (``database is locked``, an aborted statement), read off the text AS LOGGED. The
    journal's text has the passphrases out of it, and a passphrase that is a piece of those phrases (``database``,
    ``interrupted``) would take the phrase out with it and zero the count: so the flags are taken before the scrub and kept as
    fields, which hold a boolean and no text."""
    blob = (message[:500] + traceback_tail[-1500:]).lower()
    found = {}
    if "database is locked" in blob:
        found["locked"] = True
    if "interrupted" in blob or ("exceeded the" in blob and "deadline" in blob):
        found["interrupted"] = True
    return found


#: How much of a record's text is read for the names it holds, before it is cut to what is kept (row 1647).
_READ_CHARS = 20_000


class _JsonlErrorHandler(logging.Handler):
    """Every WARNING-or-above record of every logger in the process enters THIS journal here, and the debug bundle carries
    the journal (``recent_errors``): the text of every module's exception, however it was logged, becomes an entry here. It is
    not the only place a record is written (the log files and the console that ``setup_logging`` attaches are their own sinks:
    docs/ledger/OPEN_QUEUE.md). The message and the traceback are scrubbed of every passphrase the process holds
    (``secret_scrub.scrubbed``: as typed, as an SQL literal, as ``repr`` and as JSON write it, and written again by each other,
    up to three deep) BEFORE the cut that keeps their first 500 and last 1,500 characters, because a text cut first can split a
    passphrase and keep half of it. It is the net under the per-site scrubs (``log_failure`` and the handlers the static guard
    reads), and it knows only the passphrases the process holds: one typed into a request being served, or a backup's, is the
    site's to take out. When what the process holds cannot be read the entry carries ``secret_scrub.UNREADABLE_TEXT`` where the
    message and the traceback would be: the record is still counted, and nothing it said is kept.

    It is the one handler that stands behind no ``SecretFilter`` (``scrubs_its_own_records``: ``protect_handlers`` leaves it
    alone), because the counts the summary reports are read off the words AS LOGGED, and a filter in front would take a
    passphrase that is a piece of ``database is locked`` out of them first."""

    scrubs_its_own_records = True  # the name is ``secret_scrub.SCRUBS_ITS_OWN_RECORDS``

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        try:
            raw_message = record.getMessage()
            entry: dict[str, Any] = {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "level": record.levelname,
                "logger": record.name,
                "message": scrubbed(raw_message)[:_READ_CHARS],
            }
            raw_tb = ""
            flag_tb = ""  # the words AS RAISED, read for two booleans and never stored: a driver's class-only record would lose them
            if record.exc_info and record.exc_info[0] is not None:
                # A UnicodeError names a character and its offset, a piece of a key that no scrub knows: the class and the
                # frames only (also when it is the cause of another error or a member of an exception group).
                raw_tb = record_traceback(record.exc_info[1]) if record.exc_info[1] is not None else ""
                try:
                    flag_tb = "".join(traceback.format_exception(*record.exc_info))
                except Exception:  # noqa: BLE001 - an unreadable chain: the flags are read off the stored text instead
                    flag_tb = ""
            else:
                # A handler that holds a passphrase logs through ``secret_scrub.log_failure``, which writes the
                # traceback as TEXT with the secrets out of it (a record's ``exc_info`` carries the message as raised)
                # and hands it over as an attribute, so the bundle keeps the frames that say where the failure was.
                attached = getattr(record, TRACEBACK_ATTRIBUTE, None)
                if isinstance(attached, str):
                    raw_tb = attached
            if raw_tb:
                entry["traceback_tail"] = scrubbed(raw_tb)[-_READ_CHARS:]
            entry.update(_flags(raw_message, flag_tb or raw_tb))
            entry = without_names(entry)  # row 1647: before the cuts, which could take the words a name is known by
            entry["message"] = entry["message"][:500]
            if raw_tb:
                entry["traceback_tail"] = entry["traceback_tail"][-1500:]
        except Exception:  # noqa: BLE001 - the log must never break the app
            return
        _append(entry)


def note_boot() -> None:
    """Append a session-start marker so a debug bundle shows clear session
    boundaries. Best-effort; never raises. Called from install() at every boot."""
    _append(
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "level": _BOOT_LEVEL,
            "logger": "app",
            "message": "--- app session started ---",
        }
    )


def note_http_error(method: str, path: str, status: int) -> None:
    """Record an HTTP error RESPONSE (status >= 400) the client received, so the
    downloadable diagnostic log shows EVERY error code the UI saw — not only the ones
    an endpoint happened to log (a 404 on an unmatched route logs nothing otherwise).

    Best-effort; never raises. Identical (method, path, status) is throttled to once
    per ``_HTTP_THROTTLE_S`` so a poll loop cannot flood the capped log. Level
    ``HTTP`` keeps these out of the problem/lock counts (a response code is not, by
    itself, an app fault). It records the status, a standard method and the ROUTE TEMPLATE the caller names as ``path``
    (never the raw path, which the caller typed: ``request_label``) and NEVER the response's text
    (``tests/test_restore_paths_scrub_passphrase.py`` pins that it takes none): the words of a response are the caller's own."""
    try:
        method = safe_method(method)  # a method is any token the client sends
        key = (method, str(path), int(status))
        now = time.monotonic()
        with _marked(), _LOCK:
            last = _http_last.get(key)
            if last is not None and (now - last) < _HTTP_THROTTLE_S:
                return
            if len(_http_last) > _HTTP_KEYS_CAP:
                _http_last.clear()
            _http_last[key] = now
        # _append (which re-acquires _LOCK) runs AFTER the `with` block releases it.
        msg = f"HTTP {status} {method} {path}"
        _append(
            {
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "level": _HTTP_LEVEL,
                "logger": "http",
                "status": status,
                "method": method,
                "path": str(path),
                "path_kind": "route",
                "message": msg,
            }
        )
    except Exception:  # noqa: BLE001 - diagnostics must never break the app
        return


def _without_query(url: str | None) -> str | None:
    """``url`` up to its first ``?`` or ``#``."""
    return None if url is None else re.split(r"[?#]", str(url), maxsplit=1)[0]


def note_frontend_error(
    kind: str,
    message: str,
    *,
    source: str | None = None,
    endpoint: str | None = None,
    lineno: int | None = None,
    ui_lang: str | None = None,
) -> None:
    """Record a BROWSER error captured by the frontend (window.onerror /
    unhandledrejection / a failed fetch), so the "browser-unverified" debt becomes
    OBSERVABLE — a ``t is not defined`` or a dead click shows in the debug bundle
    instead of the maintainer finding it one tab at a time (recursive-augmentation
    log #1).

    Local-only, no PII by design (error text + which function/endpoint only — the
    frontend is instructed to send nothing user-typed). Best-effort; never raises;
    identical (kind, message, source) is throttled so a render loop can't flood the log.
    """
    try:

        def clean(value: object, cut: int) -> str:
            """The browser's words with the passphrases the process holds out of them, and only then cut: a text cut first can
            split a passphrase and keep half of it (the browser sends its words whole for the same reason)."""
            return scrubbed(str(value))[:cut]

        # The URL a failed fetch names, and the script a browser error came from, without the query or the fragment: what a
        # person typed into the page's address bar travels in them, and the report is a file the debug bundle carries.
        source = _without_query(source)
        endpoint = _without_query(endpoint)
        k = (clean(kind, 40), clean(message, 200), clean(source or "", 200))
        now = time.monotonic()
        with _marked(), _LOCK:
            last = _frontend_last.get(k)
            if last is not None and (now - last) < _FRONTEND_THROTTLE_S:
                return
            if len(_frontend_last) > _FRONTEND_KEYS_CAP:
                _frontend_last.clear()
            _frontend_last[k] = now
        entry: dict[str, Any] = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "level": _FRONTEND_LEVEL,
            "logger": "frontend",
            "kind": clean(kind, 40),
            "message": without_paths(clean(message, _READ_CHARS))[:500],  # a refusal the page shows can name a chosen folder (row 1647)
        }
        if source:
            entry["source"] = clean(source, 300)
        if endpoint:
            entry["endpoint"] = clean(endpoint, 300)
        if lineno is not None:
            entry["lineno"] = int(lineno)
        if ui_lang:
            entry["ui_lang"] = clean(ui_lang, 16)
        _append(entry)
    except Exception:  # noqa: BLE001 - diagnostics must never break the app
        return


def install() -> None:
    """Attach the handler to the root logger (idempotent AND self-healing:
    if something cleared the root handlers — test frameworks do — re-attach).
    Records a session-start marker so bundles carry honest session boundaries.

    Also attaches the third-party noise filter DIRECTLY to the noisy loggers
    themselves — not just to this app's own JSONL handler — so the known-benign
    message classes never reach ANY handler (console included), while a genuinely
    different message from the same logger still does. A handler-level filter only
    suppresses a record for THAT ONE handler; a logger-level filter is checked
    before the record reaches any handler in the process at all (2026-07-26:
    live-confirmed on a fresh install that the prior handler-only filter still let
    htmldate.meta's noise print to the console)."""
    global _installed
    root = logging.getLogger()
    handler_present = any(isinstance(h, _JsonlErrorHandler) for h in root.handlers)
    if not handler_present:
        handler = _JsonlErrorHandler(level=logging.WARNING)
        root.addHandler(handler)
    for _name in _THIRD_PARTY_NOISE_RULES:
        _lg = logging.getLogger(_name)
        if not any(isinstance(f, _ThirdPartyCacheNoiseFilter) for f in _lg.filters):
            _lg.addFilter(_ThirdPartyCacheNoiseFilter())
    # Every handler that exists at boot (a library's ``basicConfig`` console among them) behind the passphrase filter, as the
    # handlers the app builds are. The handler above scrubs its own records; this is for the ones that write them as they are.
    protect_handlers()
    _installed = True
    if not handler_present:
        note_boot()


#: The fields of a journal record that are structure and never the exception's words (``path_kind: "route"`` marks an HTTP entry
#: that names the request by its route template and a standard method, which carry no query; an entry without it is an older one
#: and is read with its path withheld): a passphrase that is a level, a logger's name or a route must not take it out of the
#: record it labels.
_STRUCTURAL_FIELDS = frozenset({"at", "level", "logger", "path_kind"})


def _http_entry_without_raw_request(entry: dict) -> dict:
    """An HTTP entry as it may be read. Since 2026-10-07 the entry names the route TEMPLATE (``path_kind`` says so) and a standard
    method; a line written before holds the path and method exactly as the client sent them (a passphrase typed into the address
    bar was on a 404), and a locked app holds no key to take it out, so its path is withheld and its message rebuilt from
    what is left, whatever passphrases the process holds."""
    out = dict(entry)
    method = safe_method(out.get("method"))
    out["method"] = method
    if out.get("path_kind") != "route":
        out["path"] = PATH_WITHHELD
        out["message"] = f"HTTP {out.get('status')} {method} {PATH_WITHHELD}"
    return out


_STD = "|".join(sorted(STANDARD_METHODS)) + "|" + re.escape(OTHER_METHOD)
#: A route template as the app writes one: ``/`` and segments with no space, and no colon outside a ``{param:converter}``.
_TEMPLATE = rf"(?:/(?:[^\s:?{{}}]|\{{[^{{}}\s]*\}})*|{re.escape(UNMATCHED_ROUTE)})"
#: How a rate-limit line names the request since 2026-10-07: a standard method and a route template (or the fixed label).
_RATE_NEW = re.compile(rf"^(?:{_STD}) {_TEMPLATE}$")
#: A client as ``safe_client`` writes it (an address, or the fixed word), and as ``get_remote_address`` wrote one before.
_CLIENT = r"(?:[0-9A-Fa-f:.\[\]]{1,60}|\(client\)|unknown)"
_RATE_LINE = re.compile(rf"^Rate limit exceeded for ({_CLIENT}): (.*)$", re.DOTALL)
_RATE_PREFIX = "Rate limit exceeded for "
_UNHANDLED = "unhandled error on "
#: The whole head of the new unhandled-error line: ``route <standard method> <template>:``. A line that does not match it IN FULL is an
#: older one, or one a client shaped (a method token of ``route`` is its own to send): nothing after the prefix is kept, because no
#: split can tell a path with a space in it from the text that follows.
_UNHANDLED_NEW = re.compile(rf"^route (?:{_STD}) {_TEMPLATE}: ")
#: What the ``slowapi`` logger wrote and this app no longer lets it write: ``ratelimit <limit> (<key>) exceeded at endpoint: <path>``.
_SLOWAPI_MARK = " exceeded at endpoint: "


def _message_without_raw_request(message: str) -> str:
    """The message of a line written before the app named a request by its route, with the path (and the query) the client typed
    withheld; a line that names the request by its route IN FULL (a standard method, then a template or the fixed label, and nothing
    else), and every other line, as it was. Three shapes carried it: the unhandled-error line (``unhandled error on <method>
    <path>: ...``: the new wording says ``route``), the rate-limit line (its URL in full, query included) and the ``slowapi``
    library's own warning (which names the path and is now dropped at the source, so any such line is an old one)."""
    if message.startswith(_UNHANDLED) and not _UNHANDLED_NEW.match(message[len(_UNHANDLED):]):
        return f"{_UNHANDLED}{PATH_WITHHELD}"
    if message.startswith(_RATE_PREFIX):
        rate = _RATE_LINE.match(message)
        if rate is None:  # a client text that is not an address or the fixed word: the whole remainder is withheld
            return f"{_RATE_PREFIX}(client): {PATH_WITHHELD}"
        if not _RATE_NEW.match(rate.group(2).strip()):
            return f"{rate.group(0).split(': ', 1)[0]}: {PATH_WITHHELD}"
        return message
    if message.startswith("ratelimit ") and _SLOWAPI_MARK in message:
        return message.split(_SLOWAPI_MARK, 1)[0] + _SLOWAPI_MARK + PATH_WITHHELD
    return message


def _without_typed(entry: dict) -> dict:
    """``entry`` as an older version wrote it, without what a person typed or a client sent (row 1647): read this way, and rewritten
    this way on disk when the server starts."""
    if entry.get("logger") == "http":
        entry = _http_entry_without_raw_request(entry)
    elif entry.get("logger") == "frontend":
        # A report written before the query was dropped at the source: the URL of a failed fetch carried it.
        entry = {**entry, **{k: _without_query(entry[k]) for k in ("endpoint", "source") if isinstance(entry.get(k), str)}}
        if isinstance(entry.get("message"), str):
            entry["message"] = without_paths(entry["message"])
    elif isinstance(entry.get("message"), str):
        message = _message_without_raw_request(entry["message"])
        if message != entry["message"]:
            tail = entry.get("traceback_tail")
            tail = tail if isinstance(tail, str) else ""
            flags = {k: v for k, v in _flags(entry["message"], tail).items() if k not in entry}
            entry = {**entry, "message": message, **flags, **({"traceback_tail": frames_only(tail)} if tail else {})}
        entry = without_typed_text(entry, _flags)
    return entry


def _scrubbed_entry(entry: dict) -> dict:
    """``entry`` without typed text, and with the passphrases the process holds taken out of every text field that is not structure."""
    entry = _without_typed(entry)
    return {k: scrubbed(v) if isinstance(v, str) and k not in _STRUCTURAL_FIELDS else v for k, v in entry.items()}


def recent_errors(limit: int = 300, *, scrub: bool = True) -> list[dict]:
    """The newest ``limit`` records of the journal, oldest first.

    The journal is a file that outlives the build that wrote it, and a record written before the scrub existed holds whatever its
    exception said (the debug bundle carries what this returns). So what is READ has the passphrases the process holds taken out
    again (:func:`secret_scrub.scrubbed`: free while none is held, and a text it cannot check is withheld), and the file is left as
    it was. Only the passphrases held NOW can be taken out: a record that names one the process no longer holds is not recognised.
    ``scrub=False`` is for the summary, which publishes counts and times and no words, and which counts a record written before
    the flags existed by its text."""
    path = _log_path()
    if not path.exists():
        return []
    out = []
    for ln in path.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            entry = json.loads(ln)
        except json.JSONDecodeError:
            continue
        out.append(_scrubbed_entry(entry) if scrub and isinstance(entry, dict) else entry)
    return out


#: The levels :func:`older_errors` keeps: an error, never a warning. The field journal's newest 300 records covered 9 to 17 hours
#: and most of them were warnings from one logger (Wikipedia), so an error older than that window was trimmed out of the bundle
#: by warnings (field test 2026-11-14, section 9).
_ERROR_LEVELS = {"ERROR", "CRITICAL"}


def older_errors(skip_newest: int, limit: int = 50) -> dict:
    """The newest ``limit`` ERROR and CRITICAL records OLDER than the newest ``skip_newest`` records, oldest first, scrubbed
    like :func:`recent_errors`.

    The bundle carries the newest records whole; this carries the errors that window does not reach, so warnings cannot push
    an error out of the bundle while the journal still holds it. ``found`` counts every such error in the journal, so
    ``found > len(records)`` says some were left out."""
    path = _log_path()
    if not path.exists():
        return {"records": [], "found": 0, "skipped_newest": skip_newest, "limit": limit}
    lines = path.read_text(encoding="utf-8").splitlines()
    older = lines[: max(0, len(lines) - skip_newest)]
    hits: list[dict] = []
    for ln in older:
        try:
            entry = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and entry.get("level") in _ERROR_LEVELS:
            hits.append(entry)
    kept = hits[-limit:] if limit > 0 else []
    return {
        "records": [_scrubbed_entry(e) for e in kept],
        "found": len(hits),
        "skipped_newest": skip_newest,
        "limit": limit,
    }


def _logger_breakdown(records: list[dict], top: int = 15) -> dict:
    """Records per (logger, level), the largest first: which logger fills the journal. Names and counts only, no words."""
    counts = Counter((str(r.get("logger") or "?"), str(r.get("level") or "?")) for r in records)
    rows = [{"logger": lg, "level": lv, "count": n} for (lg, lv), n in counts.most_common(top)]
    return {"rows": rows, "pairs_not_listed": max(0, len(counts) - top)}


def summary() -> dict:
    """Honest metadata about the rolling log so a bundle reader can tell whether
    the error window is CURRENT — no inference, counts + timestamps only.

    Crucially answers "is the data-loss happening NOW?": ``problems_this_session``
    and ``locked_errors_this_session`` count records SINCE the latest boot marker,
    so a clean current session reads zero even when the file still holds an old
    session's errors (which would otherwise look live)."""
    records = recent_errors(limit=_CAP, scrub=False)  # counts and times, no words: see ``recent_errors``
    if not records:
        return {
            "records": 0,
            "records_cap": _CAP,
            "first_at": None,
            "last_at": None,
            "last_session_started_at": None,
            "problems_total": 0,
            "problems_this_session": 0,
            "locked_errors_total": 0,
            "locked_errors_this_session": 0,
            "interrupted_errors_total": 0,
            "interrupted_errors_this_session": 0,
            "http_errors_total": 0,
            "http_errors_this_session": 0,
            "http_status_breakdown": {},
            "note": "no error log yet — logging is installed at boot",
        }
    ats: list[str] = [str(r["at"]) for r in records if r.get("at")]
    boots: list[str] = [
        str(r["at"]) for r in records if r.get("level") == _BOOT_LEVEL and r.get("at")
    ]
    last_boot: str | None = max(boots) if boots else None

    def _is_problem(r: dict) -> bool:
        return r.get("level") in _PROBLEM_LEVELS

    def _is_locked(r: dict) -> bool:
        # The flag the record was written with (taken before the scrub, :func:`_flags`); the text for a record written
        # before the flags existed.
        blob = (r.get("message", "") + r.get("traceback_tail", "")).lower()
        return bool(r.get("locked")) or "database is locked" in blob

    def _is_interrupted(r: dict) -> bool:
        """A statement that was ABORTED mid-flight, either shape.

        Two things produce it and both matter to the same reader. ``statement_deadline``
        raises a typed ``StatementTimeout`` when a read overruns its budget; and SQLite
        itself raises "interrupted" when a progress handler returns non-zero, which is how
        that abort reaches the driver and also how a handler left armed on a POOLED
        connection interrupts the NEXT checkout on the first holder's clock. Counting them
        together is deliberate: the question a soak asks is "was work being cut short", and
        splitting the two would make each look rarer than the condition is.
        """
        blob = (r.get("message", "") + r.get("traceback_tail", "")).lower()
        return bool(r.get("interrupted")) or "interrupted" in blob or ("exceeded the" in blob and "deadline" in blob)

    def _is_http(r: dict) -> bool:
        return r.get("level") == _HTTP_LEVEL

    def _this_session(r: dict) -> bool:
        # No boot marker yet (pre-this-change logs) ⇒ count nothing as "this
        # session" rather than fabricating a boundary.
        return bool(last_boot) and bool(r.get("at")) and r["at"] >= last_boot

    def _is_frontend(r: dict) -> bool:
        return r.get("level") == _FRONTEND_LEVEL

    http_status = Counter(
        str(r.get("status")) for r in records if _is_http(r) and r.get("status") is not None
    )
    frontend_kinds = Counter(
        str(r.get("kind")) for r in records if _is_frontend(r) and r.get("kind")
    )

    return {
        "records": len(records),
        # The retention that bounds every count below, travelling WITH them: this log
        # is a rolling ring, so ``records == records_cap`` means older records were
        # trimmed and each total is a FLOOR, not a census. A count published without
        # its own ceiling is the shape of a figure that is secretly a cap.
        "records_cap": _CAP,
        "first_at": min(ats) if ats else None,
        "last_at": max(ats) if ats else None,
        "last_session_started_at": last_boot,
        "problems_total": sum(1 for r in records if _is_problem(r)),
        "problems_this_session": sum(1 for r in records if _is_problem(r) and _this_session(r)),
        "locked_errors_total": sum(1 for r in records if _is_locked(r)),
        "locked_errors_this_session": sum(
            1 for r in records if _is_locked(r) and _this_session(r)
        ),
        "interrupted_errors_total": sum(1 for r in records if _is_interrupted(r)),
        "interrupted_errors_this_session": sum(
            1 for r in records if _is_interrupted(r) and _this_session(r)
        ),
        "http_errors_total": sum(1 for r in records if _is_http(r)),
        "http_errors_this_session": sum(1 for r in records if _is_http(r) and _this_session(r)),
        "http_status_breakdown": dict(http_status),
        "frontend_errors_total": sum(1 for r in records if _is_frontend(r)),
        "frontend_errors_this_session": sum(
            1 for r in records if _is_frontend(r) and _this_session(r)
        ),
        "frontend_kind_breakdown": dict(frontend_kinds),
        # Which logger fills the journal: the field journal's window was mostly one logger's warnings.
        "logger_breakdown": _logger_breakdown(records),
    }
