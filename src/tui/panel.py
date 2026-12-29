"""The terminal panel: the ONE window the app keeps open while it runs, whether a browser is open or not (R600 2026-11-08, R658 2026-11-11).

WHY. On an instance left running for days, the browser tab is the largest thing the app costs and the least used: on a 3 GB Qubes VM a
browser frees 0.5 to 1 GB when it closes, and every job the operator cares about (collection, downloads, backups, imports, the AI jobs,
the diagnostics archive) runs inside the server whether a tab is open or not. What was missing was a way to SEE that from the window that
holds the server, and to get the browser back. This module is that view: a small curses screen, clickable where the terminal sends mouse
clicks, readable with keys where it does not (an SSH session, a terminal with no mouse).

WHAT IT SHOWS (R658, R1254). A status header; the jobs as the task manager lists them, one row each (a bar and a percentage, the counts,
a download's own measured rate, what the job says about itself, and why it stands still), gone when there is none; then an ACTIVITY LOG: one dated line per thing that happened (the app answered, collection started,
a download reached 40 %, a backup finished, the network went offline, the app stopped answering and answered again), appended one after
the other for as long as the app runs, newest at the bottom, scrollable with the arrows, PgUp/PgDn and the mouse wheel. The lines are
the differences between successive reads of the same endpoints the browser's task manager reads; nothing is written to disk and nothing
new is computed by the server for it. The newest LOG_KEEP lines are kept in memory, and the header says how many older ones were let go.

IT DOES NOT FLICKER (R1254, the 2026-12-27 field report). The window is also the server's console: each request wrote a line at its bottom,
which scrolled the panel up, and the panel then erased the window and drew itself again. Now it says on its health read that it is drawing
(``X-OO-Panel``), and the server keeps its console lines in memory meanwhile (``src/utils/console_hold.py``; the "l" view brings them out);
and a full repaint writes every row over what is there, without erasing first.

IT DOES NOT CLOSE WHILE THE APP RUNS (R658, the 2026-11-11 field report: "the UI disappeared when I clicked on it after some time"). Three
things used to end it: a "Close panel" button one click away from the others; a "Show log" button that left curses until Enter, which a
click never sends; and a silence rule (20 s on Windows, 5 min elsewhere) that closed it whenever a busy or sleeping server stayed quiet,
and on Windows closed the window with it. Now there is no close button, the log view returns on any key, and silence is SHOWN ("not
answering for 3m 12s"), never acted on. The panel ends only when the server's process has ended, which it checks by the process's
identity (pid AND start time through psutil, so a pid reused by another program is never mistaken for the server), or on a signal. An
error inside the panel redraws it with its log intact instead of ending it (RESTARTS_MAX in RESTART_WINDOW_S, then it says so and ends).

WHAT IT MAY DO, AND WHAT IT NEVER DOES.
  * It talks to ONE host, the literal loopback address below, on the launcher's port. It is not configurable: an address taken from the
    environment or the command line could point this at another machine, and nothing here should ever leave the computer.
  * It reads only what the browser's own task manager reads (``/api/health``, ``/api/system/lock-state``, ``/api/system/vitals``,
    ``/api/scheduler/status``, ``/api/jobs``, and ``/api/backup/import-queue/status`` while an import runs), plus the interface language the browser reported (``/api/ai/interface-language``, a
    read-only GET, once a minute), and only while it is on screen.
  * On the app it changes two things: ``/api/scheduler/stop`` (pause collection, which engages airplane mode, a move TOWARD offline) and
    ``/api/system/shutdown`` (the app's own power button, once ``y`` is typed). On ONE chosen job (R1255) it does what the task manager's
    row offers and through the same routes (:func:`job_controls`): pause, cancel or stop (these two once ``y`` is typed under a question that names the job), a
    place in the download queue, resume; and the collection speed, a setting. A download is resumed only while the app says it is online,
    and that it would go over the transport the user approved it on (R772, and the server checks again); in every other case nothing is sent
    and the browser opens where the question is asked. The summary and translation queue is resumed only while the local AI answers; nothing here starts one.
    It NEVER resumes collection or brings the app online (R601): every offline-to-online move passes the browser's one consent popup (invariant #14), which lists the local interfaces and names the action; a key in a terminal would be a second, lesser gate beside it.
  * It NEVER asks for, reads, holds or prints the passphrase. A locked app is shown as locked, with the way to unlock: open the UI.
  * It imports nothing from the app but the list of held secret variables (``secret_scrub.HELD_ENV_VARS``, standard library only), so
    it costs a few megabytes, not the server's footprint twice. It drops those variables from its own environment as it starts, so
    no browser it opens can inherit them (on Windows ``os.startfile`` cannot be handed an environment).

THE STOP PATHS ARE THE LAUNCHER'S, UNCHANGED. The panel runs in cbreak mode, never raw, so Ctrl-C still reaches the whole foreground group
as a terminal SIGINT (the server takes its graceful path, the launcher records the stop) and the panel itself just restores the terminal and
ends. Closing the window still sends the hangup that stops the app. "Stop app" is the in-app power button over loopback, so the launcher
sees the same exit (143) it already reads as a stop somebody asked for.

IN THE PERSON'S LANGUAGE (R665, OPEN_QUEUE item 39). The words come from the browser's own locale files through ``src/tui/locale.py``:
the language the browser last reported to the app, else the terminal's locale, else English (``OO_PANEL_LANG`` overrides), English for
any missing string. Arabic stays in English with one line saying why: curses cannot shape it or lay it right to left. Lines already in
the log keep the language they were written in (the log is append-only), and widths are measured in terminal cells, so CJK labels and
buttons line up. The keys o, p, l, s never change with the language.

WINDOWS (anticipated; not run on Windows). Python's curses is absent there unless the ``windows-curses`` package is installed (a marker
dependency since R602, on the platforms it publishes wheels for), so without it :func:`main` says so and ends, and ``launch.cmd`` only
asks for the panel when ``import curses`` works. Since R658 it runs IN the launcher's window, started by ``launch_server.ps1`` with the
server's pid, so there is one window and closing it stops the app, as on Linux (it used to open a second window that a quiet server
closed after 20 s). ``os.kill`` is never used to test a pid (on Windows it TERMINATES the process), and the browser opens through
``os.startfile``.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import locale
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from src.monitoring.secret_scrub import HELD_ENV_VARS
from src.tui import locale as L

try:  # absent on Windows without windows-curses; main() says so and ends
    import curses
    from curses import error as CursesError
except ImportError:  # pragma: no cover - exercised on Windows only
    curses = None  # type: ignore[assignment]
    CursesError = OSError  # type: ignore[misc,assignment]  # never raised: main() ends before any curses call

#: The only host this panel ever connects to. Loopback by construction, never read from argv or the environment.
HOST = "127.0.0.1"
#: How often the data is read: faster while something runs, slower when the machine is idle.
REFRESH_BUSY_S = 3.0
REFRESH_IDLE_S = 8.0
#: The whole screen is written again this often, over any line printed on it (never cleared first: a clear is a flicker).
REPAINT_S = 2.0
#: "Stop app", Cancel and Stop ask first. Only this key answers yes, within this many seconds; every other key and any click withdraws the
#: question. It is not a key that asks, so no key held down and no repeat of a press can ever confirm (R1255).
CONFIRM_KEY = "y"
STOP_CONFIRM_S = 10.0
NOTICE_LINES = 4  # a question or an answer above the buttons takes up to this many lines
#: The same key this soon after itself is a key held down: it does nothing. Any key or click this soon after a question came before the
#: question could be read: it leaves it open and answers nothing.
KEY_QUIET_S = 0.3
KEY_REPEAT_S = 1.2  # the first repeat of a held key comes later than the others: the same key sooner than this is not a second "speed" or "open"
SAME_AGAIN_S = 3.0  # the same control on the same job sooner than this is not sent twice
#: ONLY when the server's identity cannot be pinned (a pid given but psutil missing or refused): a pid can be REUSED by another process
#: once the server has ended, so a long silence still ends the panel there. With the identity pinned, silence never ends it (R658).
GONE_WITH_PID_S = 300.0
NEVER_ANSWERED_WITH_PID_S = 1800.0
#: run()'s answer when it ended because the server stayed silent: main() says so instead of vanishing like a crash.
SILENT_EXIT = 11
#: main()'s answer when the panel itself failed too often to keep redrawing it.
PANEL_FAILED = 4
#: An error inside the panel redraws it, at most this many times in this many seconds.
RESTARTS_MAX = 5
RESTART_WINDOW_S = 600.0
#: The largest response read: the job list of a busy instance is tens of kilobytes.
MAX_BODY = 4_000_000
#: The activity lines kept in memory (about 200 bytes each). Older ones are let go, and the screen says how many.
LOG_KEEP = 20_000
#: A running job with a percentage gets one line each time it crosses a multiple of this.
MILESTONE_PCT = 10
#: Job kinds the log leaves to other lines: the collection loop has its own (from the scheduler), and the fetch in flight changes host
#: every second, which would bury everything else (the header names the host instead).
LOG_SKIP_KINDS = ("collect", "fetch")
#: The activity log keeps at least this many rows, whatever the job rows above it need.
LOG_MIN_ROWS = 5
#: The width of a job's bar, in cells.
BAR_COLS = 16
#: The header that tells the server whether this panel draws the window they share (``src/utils/console_hold.py``).
WINDOW_HEADER = "X-OO-Panel"

IS_WINDOWS = os.name == "nt"
#: How often the language the browser reported is read again (R665): a switch in the UI reaches the panel within this.
LANG_RECHECK_S = 60.0

#: The panel's words (R665). English until main() reads the person's choice; tests set it with :func:`set_language`.
_TR = L.Translator()


def set_language(tr: L.Translator) -> None:
    global _TR
    _TR = tr


def _t(text: str) -> str:
    return _TR.t(text)


def _tf(text: str, /, **values: object) -> str:
    return _TR.tf(text, **values)

Fetch = Callable[..., Any]


#: Row 1078 (R1037): the app refuses a POST, PUT, PATCH or DELETE that does not carry its per-start token, which a program on
#: this computer reads from GET /api/legal/action-token. Kept here per port, in memory only (never logged or written), and read
#: again once when the app says it is stale (it restarted).
_ACTION_TOKENS: dict[int, str] = {}
_STATE_CHANGING = frozenset({"DELETE", "PATCH", "PUT", "POST"})


def _one(port: int, method: str, path: str, data: bytes | None, headers: dict[str, str], timeout: float) -> tuple[int, bytes, bool]:
    """One HTTP exchange: (status, body, whether the app said the token was stale)."""
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read(MAX_BODY), resp.getheader("X-OO-Action-Token-Refused") == "1"
    finally:
        conn.close()


def _action_token(port: int, timeout: float, again: bool = False) -> str:
    if again or port not in _ACTION_TOKENS:
        status, raw, _stale = _one(port, "GET", "/api/legal/action-token", None, {"Accept": "application/json"}, timeout)
        data = json.loads(raw or b"{}") if status == 200 else None
        got = data.get("token") if isinstance(data, dict) else None
        _ACTION_TOKENS[port] = got if isinstance(got, str) else ""
    return _ACTION_TOKENS[port]


#: What this panel tells the server about the window they share: "drawing", "messages", or None when the window is not the server's
#: (a panel that only watches an app started elsewhere), which holds nothing back.
_WINDOW: list[str | None] = [None]


def api(port: int, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 3.0) -> Any:
    """One JSON request to the local app. Returns the decoded body, ``{"_error": status}`` for an HTTP error, or None when unreachable.

    No Origin or Referer header is sent: the app's CSRF guard refuses only a foreign one; a state-changing request also carries the
    app's per-start token (row 1078), which the guard requires of every caller. A JSON body goes with its Content-Type,
    which the app requires (fastapi's strict content type)."""
    try:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if path == "/api/health" and _WINDOW[0]:
            headers[WINDOW_HEADER] = _WINDOW[0]
        changing = method.upper() in _STATE_CHANGING
        if changing:
            headers["X-OO-Action-Token"] = _action_token(port, timeout)
        status, raw, stale = _one(port, method, path, data, headers, timeout)
        if changing and stale:  # the app restarted and made a new token; the refusal came before any route ran
            fresh = _action_token(port, timeout, again=True)
            if fresh and fresh != headers["X-OO-Action-Token"]:
                headers["X-OO-Action-Token"] = fresh
                status, raw, stale = _one(port, method, path, data, headers, timeout)
        if status >= 400:
            return {"_error": status}
        return json.loads(raw or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        return None


@dataclass
class Job:
    kind: str
    label: str
    state: str
    percent: float | None = None
    done: float | None = None
    total: float | None = None
    unit: str = ""
    id: str = ""
    detail: str = ""  # what the job says about itself, in the panel's language
    why: str = ""  # why it is not moving, or how it failed
    rate: float | None = None  # bytes a second, measured by the download itself
    eta_s: float | None = None
    idle_s: float | None = None
    elapsed_s: float | None = None
    queue_position: int | None = None
    actions: tuple[str, ...] = ()  # what the server says can be done with it
    retrying: bool = False  # a failed download that tries again by itself
    held: bool = False  # a download that waits for a click because the transport changed
    as_approved: bool = False  # a stopped download whose transport is, known and read just now, the one it was approved on

    @property
    def key(self) -> str:
        return self.id or f"{self.kind}:{self.label}"


@dataclass
class Snapshot:
    reachable: bool = False
    version: str = ""
    lock_state: str = ""
    at_rest_claim: str = ""  # R821: what may be said at rest ("encrypted" only with evidence); lock_state is the gate's word
    locked: bool = False
    encrypting: bool = False  # row 1021: the encryption asked for at this start is running
    online: bool | None = None
    collecting: bool = False
    collect_phase: str = ""
    rss_bytes: int | None = None
    cpu_percent: float | None = None
    uptime_s: float | None = None
    jobs: list[Job] = field(default_factory=list)
    jobs_known: bool = False
    fetched_bytes: float | None = None  # what the collector has received since the app started, and when that was read
    fetched_at: float | None = None
    jobs_at: float | None = None  # when ``jobs`` was read (wall clock), set when a later read could not list them and these are kept

    @property
    def running(self) -> list[Job]:
        return [j for j in self.jobs if j.state == "running"]

    @property
    def busy(self) -> bool:
        return self.collecting or bool(self.running)

    @property
    def fetching(self) -> str:
        """The host of the fetch on the wire right now (the jobs API gives the domain only, never the URL), or ""."""
        return next((j.label for j in self.jobs if j.kind == "fetch" and j.state == "running"), "")


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def fmt_num(v: float) -> str:
    """A whole number with its thousands grouped the way the panel's language writes them."""
    whole = round(v)
    if _TR.code in ("hi", "bn") and abs(whole) >= 100_000:  # the last three digits, then pairs: 12,34,567
        head, tail = divmod(abs(whole), 1000)
        pairs = ""
        while head >= 100:
            head, two = divmod(head, 100)
            pairs = f"{two:02d},{pairs}"
        return f"{'-' if whole < 0 else ''}{head},{pairs}{tail:03d}"
    sep = {"en": ",", "zh": ",", "ja": ",", "hi": ",", "bn": ",", "fr": " ", "ru": " "}.get(_TR.code, ".")
    return f"{whole:,}".replace(",", sep)


def _printable(text: str) -> str:
    """``text`` with nothing that could move the cursor: a file name or an error may hold a line end or an escape."""
    return "".join(ch if ch.isprintable() else " " for ch in text)


def server_text(text: Any, frame: Any = None, values: Any = None) -> str:
    """A label or a detail of the jobs API in the panel's language, by the task manager's rules (``jobLabel`` in taskmanager.js): a
    fixed text is a key; a text carrying values comes with its frame, a value that is itself ``{i18n, vars}`` is a phrase of the same
    kind, a number is grouped, anything else is data. A frame that names a language by its code stays the server's English sentence:
    a terminal has no table of language names."""
    if not frame:
        return _printable(_TR.t(str(text or "")))
    out: dict[str, str] = {}
    for k, v in (values if isinstance(values, dict) else {}).items():
        if k == "language":
            return _printable(_TR.t(str(text or "")))
        if isinstance(v, dict) and v.get("i18n"):
            out[k] = server_text(v["i18n"], v["i18n"], v.get("vars"))
        else:
            n = _num(v)
            out[k] = fmt_num(n) if n is not None and n == round(n) else str("" if v is None else v)
    return _printable(_TR.tf(str(frame), **out))


#: Why a download stands still, in the task manager's own sentences (``jobWhy`` in taskmanager.js).
_PAUSED_BY = {
    "airplane": "Paused by airplane mode. Resume asks to go online first.",
    "operator": "Paused by you.",
    "restart": "Paused when the app stopped mid-download; the partial file is kept.",
}
#: Why a queued download never starts by itself: its transport changed (R768, R769), in the same sentences.
_HELD_BY = {
    "settings": "Held because the safety settings could not be read: nothing is sent until they can be read again. Resume the queue once they can be read.",
    "unprotected": "Held because protected mode was switched off: this download had started, or was queued, through your proxy. It does not go on over the direct connection until you resume the queue.",
    "proxy": "Held because the proxy was changed: this download had started, or was queued, through another proxy. Resume the queue to download it through the proxy now set.",
    "unverified": "Held because the app cannot confirm the transport this download was queued under: it was queued before the app was restarted or updated. Resume the queue to download it through the transport now in force.",
}
_HELD_OTHERWISE = "Held because protected mode was switched on: this download had started, or was queued, over a direct connection. Resume the queue to download it through your proxy."
#: Why collection is paused by the app itself (``storagePausedText`` there).
_COLLECT_PAUSED = {
    "paused-damaged": "Paused: the database reported damage",
    "paused-verifying": "Paused: checking the data files after an unexpected stop",
    "paused-low-memory": "Paused: low memory",
    "paused-wal-pinned": "Paused: the database log has grown too large",
    "paused-low-disk": "Paused: the data drive is nearly full",
}


def _job_why(j: dict[str, Any], state: str) -> str:
    if state == "queued" and j.get("held_by"):
        return _TR.t(_HELD_BY.get(j["held_by"], _HELD_OTHERWISE))
    if state == "paused" and j.get("paused_by") in _PAUSED_BY:
        return _TR.t(_PAUSED_BY[j["paused_by"]])
    if state == "failed" and j.get("error"):
        line = _tf("{prefix}: {text}", prefix=_t("Failed"), text=str(j["error"]))
        wait = _num(j.get("retry_in_s"))
        if wait is not None:
            line += " · " + _tf("Retrying in {n} min (attempt {k} of {max})", n=max(1, math.ceil(wait / 60)), k=j.get("attempts") or 1,
                                max=j.get("max_attempts") or "")
        return _printable(line)
    return ""


def _epoch(v: Any) -> float | None:
    """An ISO time of the scheduler as epoch seconds; None when there is none."""
    from datetime import UTC, datetime

    try:
        d = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp()


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _read_import(job: Job, status: Any) -> None:
    """What the import run's own status says about the step under way, on the run's row: the step's counters, never a figure for the
    whole run (its parts are different kinds of work, so the run's percentage counts its steps, as in the import window)."""
    if not isinstance(status, dict) or status.get("state") != "running":
        return
    job.elapsed_s = _num(status.get("elapsed_s"))
    live = _dict(status.get("live"))
    p = _dict(live.get("progress")) or live
    bits = []
    if _num(p.get("phase_index")) and _num(p.get("phase_total")):
        bits.append(_tf("phase {n} of {total}", n=p["phase_index"], total=p["phase_total"]))
    for done_key, total_key, frame in (("merge_step", "merge_steps", "steps"), ("reindex_done", "reindex_total", "articles")):
        total = _num(p.get(total_key))
        if total:
            done = _num(p.get(done_key)) or 0.0
            values = {"done": fmt_num(done), "total": fmt_num(total)}
            bits.append(_tf("{done} of {total} steps", **values) if frame == "steps" else _tf("{done} of {total} articles", **values))
            bits.append(f"{whole_pct(done, total, None)} %")
    job.detail = " · ".join(bits)


def whole_pct(done: float | None, total: float | None, percent: float | None) -> int | None:
    """A whole percentage that never reads 100 while work is left, as the task manager writes it; None when there is none to write."""
    if done is not None and total and done >= total:
        return 100
    raw = percent if percent is not None else (100 * (done or 0) / total if total else None)
    return None if raw is None else min(99, max(0, round(raw)))


def _collect_row(job: Job, snap: Snapshot, sch: dict[str, Any]) -> None:
    """The collection row says how far the pass is, or when the next one starts, from the scheduler's own status."""
    prog = sch.get("progress") if isinstance(sch.get("progress"), dict) else None
    phase = _printable(str(sch.get("phase") or ""))
    if prog and _num(prog.get("total")) and snap.online is not False:
        job.done, job.total, job.unit = _num(prog.get("done")) or 0.0, _num(prog.get("total")), "sources"
        job.percent = None
        job.detail = _printable(str(prog.get("current") or ""))
    elif not sch.get("active"):
        nxt = _epoch(sch.get("next_run"))
        if nxt is not None and snap.online is not False:
            job.detail = _tf("{prefix}: {text}", prefix=_t("Next pass"), text=time.strftime("%H:%M", time.localtime(nxt)))
    if phase in _COLLECT_PAUSED:
        job.why = _TR.t(_COLLECT_PAUSED[phase])


def read_jobs(payload: Any) -> list[Job] | None:
    """The rows of ``GET /api/jobs``, or None when it did not answer with a list."""
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return None
    out: list[Job] = []
    for j in payload["jobs"]:
        if not isinstance(j, dict):
            continue
        prog: dict[str, Any] = j["progress"] if isinstance(j.get("progress"), dict) else {}
        rate: dict[str, Any] = j["rate"] if isinstance(j.get("rate"), dict) else {}
        state = _printable(str(j.get("state") or ""))
        pos = _num(j.get("queue_position"))
        left_out = _num(j.get("items_left_out"))
        out.append(Job(
            kind=str(j.get("kind") or ""),
            label=server_text(j.get("label") or j.get("kind") or "job", j.get("label_i18n"), j.get("label_vars")),
            state=state,
            percent=_num(prog.get("percent")) if _num(prog.get("total")) else None,  # without a total the server's 0 % is no measure
            done=_num(prog.get("done")),
            total=_num(prog.get("total")),
            unit=_printable(str(prog.get("unit") or "")),
            id=str(j.get("id") or ""),
            detail=server_text(j.get("detail"), j.get("detail_i18n"), j.get("detail_vars")),
            why=_tf("{prefix}: {text}", prefix=_t("Left out"), text=fmt_num(left_out)) if left_out else _job_why(j, state),
            rate=_num(rate.get("bytes_per_s")) if rate.get("measured") else None,
            eta_s=_num(rate.get("eta_seconds")) if rate.get("measured") else None,
            idle_s=_num(rate.get("idle_s")) if not rate.get("measured") else None,
            elapsed_s=_num(j.get("elapsed_s")),
            queue_position=int(pos) if pos else None,
            actions=tuple(a for a in j["actions"] if isinstance(a, str)) if isinstance(j.get("actions"), list) else (),
            retrying=j.get("retry_in_s") is not None,
            held=bool(j.get("held_by")),
            as_approved=j.get("resume_as_approved") is True,
        ))
    return out


def take_snapshot(port: int, fetch: Fetch = api) -> Snapshot:
    """Read the app's state the way the browser's task manager does. Every read may fail on its own; what failed is shown as unknown."""
    snap = Snapshot()
    health = fetch(port, "GET", "/api/health")
    if not isinstance(health, dict) or "_error" in health:
        return snap
    snap.reachable = True
    snap.version = _printable(str(health.get("version") or ""))
    lock = fetch(port, "GET", "/api/system/lock-state")
    if isinstance(lock, dict) and "_error" not in lock:
        snap.lock_state = str(lock.get("state") or "")
        snap.at_rest_claim = str(lock.get("at_rest_claim") or "")
        snap.locked = bool(lock.get("locked"))
        snap.encrypting = bool(lock.get("encrypting"))
    vit = fetch(port, "GET", "/api/system/vitals")
    if isinstance(vit, dict) and "_error" not in vit:
        proc = vit.get("process") or {}
        rss = _num(proc.get("rss_bytes"))
        snap.rss_bytes = int(rss) if rss is not None else None
        snap.cpu_percent = _num(proc.get("cpu_percent"))
        snap.uptime_s = _num(vit.get("uptime_s"))
        net = vit["scraping"] if isinstance(vit.get("scraping"), dict) else {}
        snap.fetched_bytes, snap.fetched_at = _num(net.get("bytes_total")), _num(vit.get("at"))
    sch = fetch(port, "GET", "/api/scheduler/status")
    if isinstance(sch, dict) and "_error" not in sch:
        snap.online = bool(sch["online"]) if isinstance(sch.get("online"), bool) else None
        snap.collecting = bool(sch.get("running") or sch.get("active"))
        snap.collect_phase = _printable(str(sch.get("phase") or ""))
    jobs = read_jobs(fetch(port, "GET", "/api/jobs"))
    if jobs is not None:
        snap.jobs_known, snap.jobs = True, jobs
        for job in snap.jobs:
            if job.id == "import-queue" and job.state == "running":
                _read_import(job, fetch(port, "GET", "/api/backup/import-queue/status"))
            elif job.kind == "collect" and isinstance(sch, dict):
                _collect_row(job, snap, sch)
    return snap


def fmt_bytes(n: float | None) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1000
    return "?"  # pragma: no cover


def fmt_duration(s: float | None) -> str:
    if s is None:
        return "?"
    s = int(s)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return _tf("{d}d {h}h", d=d, h=h)
    if h:
        return _tf("{h}h {m}m", h=h, m=f"{m:02d}")
    if m:
        return _tf("{m}m {s}s", m=m, s=f"{s:02d}")
    return _tf("{s}s", s=s)


def _bar(pct: float, width: int = 16) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = round(width * pct / 100)
    return "[" + "#" * filled + "-" * (width - filled) + f"] {pct:5.1f} %"


# --------------------------------------------------------------------------- the activity log


Line = tuple[str, str]  # (text, style)


@dataclass
class LogLine:
    at: float  # wall-clock seconds, for the time shown
    text: str
    style: str = "normal"


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class ActivityLog:
    """The lines the panel shows, appended one after the other. The newest ``keep`` are held; ``dropped`` counts the ones let go."""

    def __init__(self, keep: int = LOG_KEEP) -> None:
        self.lines: deque[LogLine] = deque(maxlen=keep)
        self.total = 0
        self._day = ""

    @property
    def dropped(self) -> int:
        return self.total - len(self.lines)

    def add(self, text: str, style: str = "normal", at: float | None = None) -> None:
        at = time.time() if at is None else at
        lt = time.localtime(at)
        day = time.strftime("%Y-%m-%d", lt)
        if day != self._day:  # the panel runs for days: a line at each change of date keeps the times readable
            if self._day:
                # The weekday in the panel's language, the date in ISO order (the same in every language, never a month name to translate).
                self._append(LogLine(at, f"{_t(_WEEKDAYS[lt.tm_wday])} {day}", "date"))
            self._day = day
        self._append(LogLine(at, text, style))

    def _append(self, line: LogLine) -> None:
        self.lines.append(line)
        self.total += 1


def _lock_key(snap: Snapshot) -> str:
    """The lock state as a word of its own, so a change of LANGUAGE is never read as a change of state (it compares keys, not text)."""
    if snap.lock_state == "encrypt-at-start":
        return "at-start-running" if snap.encrypting else "at-start"  # row 1021: a plaintext library waits for the answer in the UI (encrypt now, or start without)
    if snap.locked:
        return "locked"
    if snap.lock_state == "unlocked-plaintext":
        return "plain"
    if snap.lock_state != "unlocked-encrypted":
        return ""  # a word this panel does not know claims nothing
    # R821: the gate's word says a key is held, never that it opened the file: "encrypted" only on the server's evidence
    return "encrypted" if snap.at_rest_claim == "encrypted" else "looks"


def _lock_text(snap: Snapshot) -> tuple[str, str] | None:
    key = _lock_key(snap)
    if key == "locked":
        return _t("Locked: open the UI to unlock. Collection and jobs start after you unlock."), "warn"
    if key == "at-start-running":
        return _t("Encrypting the library at this start; the app is unavailable until this ends."), "warn"
    if key == "at-start":
        return _t("Waiting for an answer in the UI: encrypt the library now, or start without encrypting. Nothing is open until then."), "warn"
    if key == "plain":
        return _t("Unlocked (the database is not encrypted)."), "ok"
    if key == "encrypted":
        return _t("Unlocked (encrypted)."), "ok"
    if key == "looks":
        return _t("Unlocked (looks encrypted; not yet checked with your key)."), "ok"
    return None


def _job_detail(j: Job) -> str:
    if j.percent is not None:
        return f"{j.percent:.0f} %"
    if j.done:
        if j.unit == "bytes":
            return fmt_bytes(j.done) + (f"/{fmt_bytes(j.total)}" if j.total else "")
        return f"{j.done:.0f}" + (f"/{j.total:.0f}" if j.total else "") + (f" {j.unit}" if j.unit else "")
    return ""


#: A job's state as the log says it. A state not listed here is shown as the server sent it, never mapped onto the nearest word.
_STATE_WORDS = {"running": "started", "queued": "queued", "paused": "paused", "failed": "FAILED", "done": "finished",
                "scheduled": "scheduled"}


def _state_word(state: str) -> str:
    return _t(_STATE_WORDS[state]) if state in _STATE_WORDS else (state or _t("changed"))


class Watcher:
    """Turns successive snapshots into activity lines. Pure apart from its own memory of the previous read (tested without curses)."""

    def __init__(self) -> None:
        self.prev: Snapshot | None = None
        self.ever = False
        self.silent_since: float | None = None  # monotonic
        self.said_silent = False
        self.milestones: dict[str, int] = {}
        self.last_jobs: list[Job] | None = None  # the last read that listed the jobs: one failed read does not replay them all

    def silent_for(self, now: float) -> float | None:
        return None if self.silent_since is None else now - self.silent_since

    def observe(self, snap: Snapshot, now: float) -> list[Line]:
        out: list[Line] = []
        if not snap.reachable:
            if self.silent_since is None:
                self.silent_since = now
            if self.ever and not self.said_silent:
                out.append((_t("The app stopped answering. It may be busy, stopping, or the computer slept; the panel keeps trying."), "warn"))
                self.said_silent = True
            return out
        if not self.ever:
            out.append((_tf("The app answers (version {version}).", version=snap.version) if snap.version else _t("The app answers."), "ok"))
        elif self.said_silent and self.silent_since is not None:
            out.append((_tf("The app answers again, after {duration} without an answer.", duration=fmt_duration(now - self.silent_since)),
                        "ok"))
        self.silent_since, self.said_silent = None, False
        prev = self.prev
        self.ever = True
        lock = _lock_text(snap)
        if lock and _lock_key(snap) != (_lock_key(prev) if prev else None):
            out.append(lock)
        if snap.online is not None and (prev is None or prev.online != snap.online):
            out.append((_t("Network: online.") if snap.online else _t("Network: offline (airplane mode)."), "normal"))
        # The phase is the scheduler's own word (an identifier, not a sentence): shown as sent, inside a translated sentence.
        phase = snap.collect_phase.replace("-", " ").replace("_", " ")
        if prev is None:
            if snap.collecting:
                out.append((_tf("Collection is running ({phase}).", phase=phase) if phase else _t("Collection is running."), "ok"))
        elif snap.collecting and not prev.collecting:
            out.append((_tf("Collection started ({phase}).", phase=phase) if phase else _t("Collection started."), "ok"))
        elif prev.collecting and not snap.collecting:
            out.append((_t("Collection stopped."), "normal"))
        elif snap.collecting and snap.collect_phase != prev.collect_phase and phase:
            out.append((_tf("Collection: {phase}.", phase=phase), "normal"))
        if snap.jobs_known:
            out.extend(self._jobs(self.last_jobs, snap.jobs, snap.collecting))
            self.last_jobs = snap.jobs
        self.prev = snap
        return out

    def _jobs(self, before: list[Job] | None, now_jobs: list[Job], collecting: bool = False) -> list[Line]:
        out: list[Line] = []
        cur = {j.key: j for j in now_jobs if j.kind not in LOG_SKIP_KINDS}
        if before is None:
            under_way = [j for j in cur.values() if j.state in ("running", "queued", "paused")]
            for j in under_way:
                d = _job_detail(j)
                head = _tf("Under way: {job} [{state}]", job=j.label, state=_t(j.state))
                out.append((f"{head}{f'  {d}' if d else ''}", "ok" if j.state == "running" else "dim"))
            if not under_way:
                out.append((_t("No other job is running.") if collecting else _t("No job is running."), "dim"))
        else:
            old = {j.key: j for j in before if j.kind not in LOG_SKIP_KINDS}
            for k, j in cur.items():
                was = old.get(k)
                if was is None or was.state != j.state:
                    word = _state_word(j.state)
                    style = "warn" if j.state == "failed" else "ok" if j.state in ("running", "done") else "normal"
                    d = _job_detail(j) if j.state in ("running", "paused", "failed") else ""
                    out.append((f"{j.label}: {word}{f'  {d}' if d else ''}", style))
            for k, j in old.items():
                if k not in cur:
                    out.append((_tf("{job}: no longer listed (finished or removed).", job=j.label), "dim"))
                    self.milestones.pop(k, None)
        for k, j in cur.items():
            if j.state == "running" and j.percent is not None:
                m = int(max(0.0, min(100.0, j.percent)) // MILESTONE_PCT)
                if k in self.milestones and m > self.milestones[k]:
                    out.append((f"{j.label}: {m * MILESTONE_PCT} %  {_bar(j.percent)}", "normal"))
                self.milestones[k] = max(m, self.milestones.get(k, m))
        return out


# --------------------------------------------------------------------------- the jobs, as the task manager lists them

#: The task manager's groups (GROUPS in taskmanager.js), as an order: collection, downloads, imports and backups, then the rest.
_KIND_RANK = {"collect": 0, "wiki-walk": 1, "import": 2, "volume-backup": 3, "folder-backup": 3, "backup-export": 3,
              "wiki-dump": 4, "osm-map": 4, "osm-update": 4}
_STATE_RANK = {"running": 0, "failed": 1, "paused": 2, "scheduled": 3, "queued": 4}


def job_order(jobs: list[Job]) -> list[Job]:
    """Collection first, then what runs, then what needs a look, then what waits (in its queue's order). The fetch on the wire is in
    the header (it changes every second) and a finished job is a line of the log."""
    shown = [j for j in jobs if j.kind != "fetch" and j.state != "done"]
    return sorted(shown, key=lambda j: (j.kind != "collect", _STATE_RANK.get(j.state, 3), _KIND_RANK.get(j.kind, 5), j.queue_position or 0))


def job_figures(j: Job, bar: int = BAR_COLS) -> list[str]:
    """The measured half of a job's row: the bar (``bar`` cells, none at 0) and the percentage, the counts with their unit, a download's
    own rate and time left. What was not measured is left out, never shown as a zero."""
    bits = []
    pct = whole_pct(j.done, j.total, j.percent)
    if pct is not None and j.state != "queued":
        filled = bar * pct // 100
        bits.append(("[" + "#" * filled + "-" * (bar - filled) + "] " if bar else "") + f"{pct:3d} %")
    if j.state != "running":
        word = _t(j.state) if j.state in ("queued", "paused", "scheduled", "failed") else _printable(j.state)
        bits.append(f"{word} #{j.queue_position}" if j.queue_position else word)
    if j.done is not None and j.state != "queued" and (j.total or j.done):
        size = fmt_bytes if j.unit == "bytes" else fmt_num
        unit = f" {_TR.t(j.unit)}" if j.unit and j.unit != "bytes" else ""
        bits.append(size(j.done) + (f" / {size(j.total)}" if j.total else "") + unit)
    if j.state == "running":
        if j.rate is not None:
            bits.append(_tf("{rate}/s", rate=fmt_bytes(j.rate)))
            if j.eta_s is not None:
                bits.append(_tf("{time} left", time=fmt_duration(j.eta_s)))
        elif j.idle_s is not None:
            bits.append(_tf("no data for {time}", time=fmt_duration(j.idle_s)))
        if not j.total and j.elapsed_s is not None:
            bits.append(_tf("running for {t}", t=fmt_duration(j.elapsed_s)))
    return bits


def _fit(bits: list[str], width: int, sep: str) -> str:
    """As many whole ``bits`` as fit: a figure cut in the middle is another figure (``1,206 / 1`` for 1,206 of 13,400)."""
    kept = list(bits)
    while len(kept) > 1 and L.cols(sep.join(kept)) > width:
        kept.pop()
    return sep.join(kept)


def _wrap(text: str, width: int) -> list[str]:
    """``text`` in lines of at most ``width`` cells, broken at a space where there is one (a Chinese or Japanese sentence has none)."""
    out: list[str] = []
    while text and width > 0:
        line = L.clip(text, width)
        if len(line) < len(text) and " " in line and text[len(line)] != " ":
            line = line[: line.rindex(" ")]
        if not line:
            break
        out.append(line.rstrip())
        text = text[len(line):].lstrip()
    return out


def job_rows(jobs: list[Job], width: int, room: int, *, dim: bool = False, chosen: str | None = None,
             at: dict[int, str] | None = None) -> list[Line]:
    """The jobs as at most ``room`` lines: a row each, its figures in one column, with what the job says about itself under it while there
    is room for that. What does not fit is counted, never dropped in silence. ``chosen``: the key of the job the controls act on, marked and
    always among those shown; ``at`` is filled with the key of the job on each line (for a click)."""
    if room <= 0 or not jobs:
        return []
    ordered = job_order(jobs)
    shown = ordered if len(ordered) <= room else ordered[: max(room - 1, 0)]
    picked = next((j for j in ordered if j.key == chosen), None)
    if picked is not None and picked not in shown:
        shown = [*shown[:-1], picked]
    w = max(width - 1, 0)
    names = max((L.cols(j.label) for j in shown), default=0)
    least = min(names, 30, w // 2)  # a name keeps this much; a narrow window takes the bar first, then the time left, then the last figures
    figures: list[list[str]] = []
    for bar, left in ((BAR_COLS, True), (BAR_COLS // 2, True), (0, True), (BAR_COLS // 2, False), (0, False)):
        figures = [job_figures(j if left else replace(j, eta_s=None), bar) for j in shown]
        if max((L.cols("  ".join(f)) for f in figures), default=0) + least + 4 <= w:
            break
    drawn = [_fit(f, w - least - 4, "  ") for f in figures]
    name_cols = min(names, max(w - 4 - max((L.cols(f) for f in drawn), default=0), least))
    counted = len(shown) < len(ordered) and room > len(shown)
    spare = room - len(shown) - (1 if counted else 0)
    # Why a job stands still comes before what a running one says about itself, when there is not room for both.
    # Once every reason has its first line, one is kept for the step a running import is at: a long reason must not push it out.
    kept = 1 if spare > sum(1 for j in shown if j.why) and any(j.kind == "import" and j.detail and j.state == "running" for j in shown) else 0
    spare -= kept
    whys = []
    for j in shown:
        lines = _wrap(j.why, w - 6)
        if len(lines) > spare:
            lines = lines[:spare]
            if lines:
                lines[-1] = L.clip(lines[-1], w - 7) + "…"
        spare -= len(lines)
        whys.append(lines)
    # Then the step an import is at (its own percentage counts whole steps), and last the site collection is at, which the header names too.
    talk = sorted((i for i, j in enumerate(shown) if j.detail), key=lambda i: {"import": 0, "collect": 2}.get(shown[i].kind, 1))
    told = set(talk[: max(spare + kept, 0)])
    out: list[Line] = []
    for i, (j, fig, why) in enumerate(zip(shown, drawn, whys, strict=True)):
        style = "dim" if dim else {"running": "ok", "failed": "warn", "paused": "warn"}.get(j.state, "normal")
        mark = "> " if j is picked else "  "
        first = len(out)
        out.append((f"{mark}{L.pad(j.label, name_cols)}  {fig}" if fig else f"{mark}{j.label}", "chosen" if j is picked else style))
        out.extend((f"      {ln}", "dim" if dim else "warn") for ln in why)
        if i in told:
            out.append((f"      {_fit(j.detail.split(' · '), w - 6, ' · ')}", "dim"))
        if at is not None:
            at.update(dict.fromkeys(range(first, len(out)), j.key))
    if counted:
        out.append(("  " + _tf("and {n} more", n=len(ordered) - len(shown)), "dim"))
    return out


# --------------------------------------------------------------------------- the screen


@dataclass
class Button:
    action: str
    label: str
    row: int = 0
    col: int = 0

    @property
    def width(self) -> int:
        return L.cols(self.label) + 4  # "[ " + label + " ]", in terminal cells (a CJK character takes two)

    def hit(self, x: int, y: int) -> bool:
        return y == self.row and self.col <= x < self.col + self.width


@dataclass
class PanelState:
    stop_confirm_until: float = 0.0
    notice: str = ""
    notice_until: float = 0.0
    scroll: int = 0  # lines back from the newest; 0 follows the log as it grows
    stop_sent: bool = False  # the app took this panel's Stop
    chosen: str | None = None  # the key of the job the controls act on
    ask: str = ""  # the control waiting for a yes ("cancel" or "halt")
    ask_job: tuple[str, str] = ("", "")  # the key (its id) and the name of the job the question is about: a yes acts on that job or on none
    ask_until: float = 0.0
    asked_at: float = 0.0  # when the open question was asked, whichever it is
    question_shown: bool = False  # the open question was drawn whole in the last frame: only then can it be answered
    sent: tuple[str, str] = ("", "")  # the last control sent and its job
    sent_at: float = 0.0
    job_lines: dict[int, str] = field(default_factory=dict)  # the job drawn on each line of the screen
    log_rows: int = 10  # the log's height as last drawn: a page of PgUp / PgDn


#: The task manager's download kinds and its local jobs (``isDl`` and ``isLocal`` in taskmanager.js), and the kinds whose own list of actions it draws.
_DOWNLOADS = ("wiki-dump", "osm-map")
_LOCAL_JOBS = ("reindex", "keyword-fold", "search-reindex")
_LISTED_JOBS = ("llm-bulk-queue", "insights-backlog", "mention-places", "reindex-backlog")
_REORDER = {"wiki-dump": "/api/jobs/dumps/reorder", "osm-map": "/api/jobs/osm/reorder"}


def queue_of(jobs: list[Job], kind: str) -> list[str]:
    """The waiting downloads of one kind, in their queue's order, by the name the queue gives them."""
    waiting = sorted((j for j in jobs if j.kind == kind and j.state == "queued"), key=lambda j: j.queue_position or 0)
    return [j.id.split(":", 1)[-1] for j in waiting]


def job_controls(j: Job, jobs: list[Job]) -> list[str]:
    """What can be done with ``j``: exactly what its row offers in the task manager (``jobRow`` in taskmanager.js, ``_jobRow`` in app-core.js),
    from the server's own lists. Stopping collection is not repeated here: it is the panel's Pause collection."""
    if j.kind in _DOWNLOADS:
        if j.state == "running":
            return ["halt-pause"]
        if j.state == "queued":
            keys = queue_of(jobs, j.kind)
            me = j.id.split(":", 1)[-1]
            at = keys.index(me) if me in keys else 0
            return [*(["resume"] if j.held else []), *(["earlier"] if at > 0 else []), *(["later"] if at < len(keys) - 1 else []), "cancel"]
        if j.state in ("paused", "failed"):
            return [*(["halt-pause"] if j.retrying else []), "resume"]
        return []
    if j.kind == "osm-update":
        return ["resume"] if j.held else []
    if j.id.startswith("task:"):
        return ["halt"] if "stop" in j.actions else []
    if j.kind in _LISTED_JOBS:
        return [a for a in ("resume", "cancel") if a in j.actions]
    if j.kind in _LOCAL_JOBS:
        out = [name for name, a in (("halt-pause", "pause"), ("resume", "resume")) if a in j.actions]
        return [*out, "cancel"] if j.kind == "keyword-fold" and "cancel" in j.actions and "pause" not in j.actions else out
    return []


def _control_label(control: str) -> str:
    return {"halt-pause": f"{_t('Pause')} (a)", "resume": f"{_t('Resume')} (r)", "earlier": "↑ (+)", "later": "↓ (-)",
            "cancel": f"{_t('Cancel')} (x)", "halt": f"{_t('Stop')} (x)"}[control]


def chosen_job(snap: Snapshot, state: PanelState) -> Job | None:
    return next((j for j in snap.jobs if state.chosen is not None and j.key == state.chosen), None)


def choose(snap: Snapshot, state: PanelState, step: int) -> None:
    """Choose the next job (``step`` 1) or the one before (-1) in the order they are listed, among those something can be done with; past
    either end, none is chosen."""
    keys: list[str | None] = [None, *(j.key for j in job_order(snap.jobs) if job_controls(j, snap.jobs))]
    at = keys.index(state.chosen) if state.chosen in keys else 0
    state.chosen, state.ask_until = keys[(at + step) % len(keys)], 0.0


def buttons_for(snap: Snapshot, *, windows: bool = IS_WINDOWS) -> list[Button]:
    # The keys stay o, p, l, s in every language (the letter in brackets says which), so a key never moves with the language.
    out = [Button("open", _t("Open UI (o)"))]
    if snap.reachable and (snap.collecting or snap.online):
        out.append(Button("pause", _t("Pause collection (p)")))
    if not windows:  # on Windows the server's lines are not kept behind the panel
        out.append(Button("log", _t("Server messages (l)")))
    out.append(Button("stop", _t("Stop app (s)")))
    if snap.reachable and not snap.locked:
        out.append(Button("speed", _t("Collection speed (m)")))
    return out


#: The rule character: a box-drawing line where the terminal can show it (main() falls back to "-" otherwise).
RULE = "─"


def _rule(title: str, width: int, right: str = "") -> str:
    w = max(width - 1, 0)
    left = f"{RULE * 2} {title} " if title else ""
    tail = f" {right} {RULE * 2}" if right else ""
    return L.clip(left + RULE * max(w - L.cols(left) - L.cols(tail), 0) + tail, w)


def _status_line(snap: Snapshot) -> str:
    key = _lock_key(snap)
    lock = {"locked": _t("Locked: open the UI to unlock"), "at-start": _t("Waiting: open the UI to encrypt or start"),
            "at-start-running": _t("encrypting the library"), "plain": _t("not encrypted"), "encrypted": _t("encrypted"),
            "looks": _t("looks encrypted")}.get(key, "?")
    net = {True: _t("online"), False: _t("offline"), None: "?"}[snap.online]
    coll = _t("collecting") if snap.collecting else _t("collection stopped")
    cpu = f"{snap.cpu_percent:.0f} %" if snap.cpu_percent is not None else "?"
    return "  ·  ".join([lock, net, coll, _tf("CPU {cpu}", cpu=cpu), _tf("memory {size}", size=fmt_bytes(snap.rss_bytes)),
                         _tf("up {duration}", duration=fmt_duration(snap.uptime_s))])


def _notice(snap: Snapshot, state: PanelState, now: float, width: int, room: int, picked: Job | None) -> list[Line]:
    """The line above the buttons, over at most ``room`` lines: an open question first, whose names are shortened until it fits whole
    (``state.question_shown``). One that does not fit shows its beginning, not the key that would answer it: it cannot be answered."""
    state.question_shown = False

    def question(ask: Callable[[int], str]) -> list[Line]:
        lines: list[str] = []
        for cols in (60, 30, 15, 6, 0):
            text = ask(cols)
            lines = _wrap(text, width)
            if len(lines) <= room and "".join("".join(lines).split()) == "".join(text.split()):
                state.question_shown = True
                return [(ln, "warn") for ln in lines]
        return [(ln, "warn") for ln in lines[:1]]

    def short(label: str, cols: int) -> str:
        cols = max(cols, 6)
        return label if L.cols(label) <= cols else L.clip(label, cols - 1) + "…"

    if state.stop_confirm_until > now:
        names = [j.label for j in snap.running if j.kind != "fetch"]

        def stop(cols: int) -> str:
            what = ", ".join(short(n, cols) for n in names[:3]) + (" " + _tf("and {n} more", n=len(names) - 3) if len(names) > 3 else "")
            jobs = [] if cols == 0 else [_tf("These jobs end: {jobs}.", jobs=what) if names else _t("No job is running.")]  # the list is above
            return " ".join([_t("Stop the app?"), *jobs,
                             _t("Type y to confirm. Any other key cancels.")])

        return question(stop)
    if state.ask and state.ask_until > now and picked is not None and picked.key == state.ask_job[0]:
        label = state.ask_job[1]
        if state.ask == "cancel":
            return question(lambda cols: _tf("Cancel {job}? Type y to confirm. Any other key keeps it.", job=short(label, cols)))
        return question(lambda cols: _tf("Stop {job}? Type y to confirm. Any other key keeps it.", job=short(label, cols)))
    if state.notice and state.notice_until > now:
        lines = _wrap(state.notice, width)
        if len(lines) > room:
            lines = [*lines[: room - 1], L.clip(" ".join(lines[room - 1:]), max(width - 1, 0)) + "…"]
        return [(ln, "warn") for ln in lines]
    return [(_t("You can close the browser: jobs keep running here. Reopen it with Open UI."), "dim")]


def build_screen(snap: Snapshot, width: int, state: PanelState, url: str, now: float, *, log: ActivityLog | None = None,
                 windows: bool = IS_WINDOWS, starting: bool = False, height: int = 24, silent_for: float | None = None,
                 watched: bool = True) -> tuple[list[Line], list[Button]]:
    """The whole screen as exactly ``height`` text lines (fewer only when the terminal is too short) and the clickable buttons,
    independent of curses (so it is tested without a terminal). ``now`` is wall-clock time."""
    log = log if log is not None else ActivityLog()
    head: list[Line] = []
    title = "Open Omniscience" + (f" {snap.version}" if snap.version else "")
    head.append((f" {title}  ·  {url}", "title"))
    if not snap.reachable:
        if starting:
            head.append((_t("Starting... the panel fills in as soon as the app answers."), "warn"))
        else:
            head.append(((_tf("The app is not answering for {duration}. It may be busy, stopping, or the computer slept; the panel keeps "
                              "trying.", duration=fmt_duration(silent_for)) if silent_for is not None else
                          _t("The app is not answering. It may be busy, stopping, or the computer slept; the panel keeps trying.")),
                         "warn"))
        head.append(("", "normal"))
    else:
        head.append((_status_line(snap), "warn" if snap.locked or _lock_key(snap).startswith("at-start") else "normal"))
        running = [j for j in snap.running if j.kind not in ("fetch",)]
        queued = [j for j in snap.jobs if j.state == "queued"]
        if not snap.jobs_known:
            now_line = _t("Jobs: not readable right now.")
        elif not running and not queued:
            now_line = _t("Now: nothing running, the app is idle.")
        else:
            now_line = _tf("Now: {running} running, {queued} queued", running=len(running), queued=len(queued))
        if snap.fetching and snap.jobs_at is None:
            now_line += "  ·  " + _tf("fetching {host}", host=snap.fetching)
        head.append((now_line, "ok" if running else "dim"))

    # The bottom block: a rule, the notice, the buttons (wrapped to the width; the chosen job's first, on lines of their own), the footer.
    # The jobs are above it, under their own rule, as the task manager lists them; the log fills what is left, newest at the bottom.
    picked = chosen_job(snap, state)
    can_act = snap.reachable and not snap.locked and snap.jobs_at is None
    if watched:
        footer = _t("Closing this window stops the app (Ctrl-C too).  ↑↓ PgUp PgDn or the wheel scroll the log; End follows it.")
    else:
        footer = _t("This panel only watches the app: Ctrl-C closes the panel and the app keeps running.")
    offered = job_controls(picked, snap.jobs) if picked is not None and can_act else []
    while True:
        own = [Button(c, _control_label(c)) for c in offered]
        btns = [*own, *buttons_for(snap, windows=windows or not watched)]  # a panel that only watches has no server messages behind it
        brow, col = 0, 0
        for i, b in enumerate(btns):
            if col and (i == len(own) or col + b.width > max(width - 1, 1)):
                brow, col = brow + 1, 0
            b.row, b.col = brow, col
            col += b.width + 2
        button_rows = brow + 1
        spare = height - len(head) - 1 - (2 + button_rows) - 1  # what the rules, the buttons, the footer and one line of the log leave
        notices = _notice(snap, state, now, width - 1, max(1, min(NOTICE_LINES, spare)), picked if offered else None)
        bottom_n = 1 + len(notices) + button_rows + 1  # rule + notice + buttons + footer
        left = height - len(head) - 1 - bottom_n
        at: dict[int, str] = {}
        rows = job_rows(snap.jobs, width, max(left - 1 - LOG_MIN_ROWS, 1 if offered and left > 2 else 0), dim=snap.jobs_at is not None,
                        chosen=state.chosen, at=at)
        if not offered or state.chosen in at.values():
            break
        offered = []  # no line for the chosen job in a window this small: nothing is offered on a job that is not on the screen
    state.job_lines = {len(head) + 1 + y: key for y, key in at.items()}
    if rows:
        read_at = time.strftime("%H:%M:%S", time.localtime(snap.jobs_at)) if snap.jobs_at is not None else ""
        if read_at and snap.reachable:  # when nothing answers at all, the header says what that may be
            read_at = _tf("as of {time} (server busy)", time=read_at)
        rows.insert(0, (_rule(_t("Processes"), width, read_at or (_t("Tab: choose a job") if can_act and any(
            job_controls(j, snap.jobs) for j in snap.jobs) else "")), "dim"))
        head.extend(rows)
    area = state.log_rows = max(height - len(head) - 1 - bottom_n, 1)
    total = len(log.lines)
    state.scroll = max(0, min(state.scroll, max(total - area, 0)))
    end = total - state.scroll
    start = max(0, end - area)
    right = ""
    if state.scroll:
        right = (_t("scrolled back: 1 newer line below, End follows") if state.scroll == 1
                 else _tf("scrolled back: {n} newer lines below, End follows", n=state.scroll))
    elif log.dropped:
        right = _tf("{n} older lines not kept", n=log.dropped)
    lines: list[Line] = [*head, (_rule(_t("Activity"), width, right), "dim")]
    shown = list(log.lines)[start:end]
    for ln in shown:
        if ln.style == "date":
            lines.append((_rule(ln.text, width), "dim"))
        else:
            lines.append((f"{time.strftime('%H:%M:%S', time.localtime(ln.at))}  {ln.text}", ln.style))
    lines.extend([("", "normal")] * (area - len(shown)))
    lines.append((_rule("", width), "dim"))
    lines.extend(notices)
    first_button_row = len(lines)
    state.question_shown = state.question_shown and first_button_row <= height
    for b in btns:
        b.row += first_button_row
    lines.extend([("", "button")] * button_rows)
    lines.append((footer, "dim"))
    return [(L.clip(t, max(width - 1, 0)), s) for t, s in lines], btns


def loopback_url(url: str, port: int) -> str:
    """The address Open UI opens: the one given only when it is plain http to loopback (no user part, which would let
    ``http://127.0.0.1:8000@elsewhere/`` through a prefix test), else the app's own address on its port."""
    from urllib.parse import urlsplit

    try:
        u = urlsplit(url)
        ok = (u.scheme == "http" and u.hostname in (HOST, "::1") and u.username is None and u.password is None
              and u.port is not None)
    except ValueError:
        ok = False
    return url if ok else f"http://{HOST}:{port}/"


def open_ui(url: str) -> bool:
    """Open the UI in the default browser, detached from this terminal so closing the window or a Ctrl-C never reaches the browser,
    and with its output thrown away so it never prints over the panel."""
    try:
        if IS_WINDOWS:
            os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606 - the app's own loopback URL
            return True
        cmd = ["open", url] if sys.platform == "darwin" else ["xdg-open", url]
        if not shutil.which(cmd[0]):
            return False
        # The browser is a third-party program that reaches the network: it is given the environment WITHOUT the held secrets.
        env = {k: v for k, v in os.environ.items() if k not in HELD_ENV_VARS}
        subprocess.Popen(  # noqa: S603 - fixed program, the app's own loopback URL
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=env,
        )
        return True
    except OSError:
        return False


def do_control(control: str, state: PanelState, snap: Snapshot, port: int, url: str, now: float, *, fetch: Fetch, opener: Callable[[str], bool],
               say: Callable[..., None], confirmed: bool = False) -> None:
    """Apply one control to the chosen job, through the route its row uses in the task manager. The job is read again first: a control is
    applied to what the job is now, not to the row drawn seconds ago. Cancel and Stop only ask, unless ``confirmed``."""
    from urllib.parse import quote, urljoin

    shown = chosen_job(snap, state)
    if shown is None:
        return
    if control in ("cancel", "halt"):
        if not confirmed:
            state.ask, state.ask_job, state.ask_until, state.asked_at = control, (shown.key, shown.label), now + STOP_CONFIRM_S, now
            return
        if (shown.key, shown.label) != state.ask_job:
            return
    elif control not in ("earlier", "later") and state.sent == (control, shown.key) and 0 <= now - state.sent_at < SAME_AGAIN_S:
        return
    state.sent, state.sent_at = (control, shown.key), now

    failed = _t("That did not go through. Do it in the UI.")
    jobs = read_jobs(fetch(port, "GET", "/api/jobs"))
    if jobs is None:
        state.sent = ("", "")
        say(failed, "warn")
        return
    job = next((j for j in jobs if j.key == shown.key), None)
    if job is None or control not in job_controls(job, jobs) or (control in ("cancel", "halt") and job.label != shown.label):  # not what was named
        say(_tf("{job}: it changed in the meantime, so nothing was sent.", job=shown.label), "warn")
        return
    job_id = quote(job.id, safe=":")

    def post(where: str, body: dict[str, Any], done: str) -> None:
        r = fetch(port, "POST", where, body)
        refused = not isinstance(r, dict) or "_error" in r
        if not refused and control == "resume" and job.kind in _DOWNLOADS:  # answered, and yet left paused or held: the app went offline since
            refused = r.get("status") not in ("downloading", "queued") or bool(r.get("held_by"))
        if not refused:
            say(_tf("{prefix}: {text}", prefix=job.label, text=done))
            return
        state.sent = ("", "")  # it may be asked again at once
        say(_t("No answer yet. The list shows whether it went through.") if r is None else failed, "warn")

    def in_browser(rest: str, text: str) -> None:
        there = urljoin(url, rest)
        say(text if opener(there) else _tf("Could not open a browser. Open this address yourself: {url}", url=there), "warn")

    if control == "halt-pause":
        post(f"/api/jobs/{job_id}/cancel", {"only": "pause"}, _t("Paused."))
    elif control == "cancel":
        if job.kind in _DOWNLOADS:
            done = _t("Paused.")  # what the server does with a waiting download: it leaves the queue and can be resumed
        elif job.kind == "llm-bulk-queue":
            done = _t("Waiting runs cancelled; finished articles stay stored.")
        else:
            done = _t("Cancelled.")
        post(f"/api/jobs/{job_id}/cancel", {}, done)
    elif control == "halt":
        post(f"/api/jobs/{job_id}/cancel", {}, _t("Stopping after the articles in flight; finished articles stay stored."))
    elif control in ("earlier", "later"):
        keys = queue_of(jobs, job.kind)
        me = keys.index(job.id.split(":", 1)[-1])
        other = me + (-1 if control == "earlier" else 1)
        keys[me], keys[other] = keys[other], keys[me]
        post(_REORDER[job.kind], {"keys": keys}, f"#{other + 1} {_t('in queue')}")
    elif control == "resume":
        if job.kind in _DOWNLOADS or job.held:  # it opens a connection (R601, R1255): sent from here only on what the user already approved
            net = fetch(port, "GET", "/api/scheduler/status")
            online = net.get("online") if isinstance(net, dict) else None
            if online is False and not job.held:
                in_browser(f"/?resume={quote(job.id, safe='')}", _t("The app is offline, so nothing was sent. The browser opens and asks first."))
                return
            if online is not True and not job.held:  # not that page: it asks only when the app is offline, and resumes at once when it is not
                in_browser("/tasks", _t("The app's state could not be read, so nothing was sent. The browser opens the task manager: resume it there."))
                return
            if job.held or not job.as_approved:
                in_browser("/tasks", _t("The connection settings changed since this download was approved, so nothing was sent. The browser opens the "
                                        "task manager, which names the connection first."))
                return
        elif job.kind == "llm-bulk-queue":
            ai = fetch(port, "GET", "/api/llm/health", timeout=10.0)
            if not isinstance(ai, dict) or ai.get("available") is not True:
                say(_t("The local AI is not running, so nothing was sent. Start it in the UI, then resume."), "warn")
                return
        post(f"/api/jobs/{job_id}/resume", {}, _t("Resumed."))


def do_speed(port: int, fetch: Fetch, say: Callable[..., None]) -> None:
    """The top bar's speed button: maximum, or the 500 kbit/s target. A setting, read again before it is turned; it opens no connection."""
    now_set = fetch(port, "GET", "/api/scheduler/config")
    mode = now_set.get("collect_rate_mode") if isinstance(now_set, dict) else None
    if mode in ("maximum", "target"):
        wanted = "target" if mode == "maximum" else "maximum"
        r = fetch(port, "PUT", "/api/scheduler/config", {"collect_rate_mode": wanted})
        if isinstance(r, dict) and r.get("collect_rate_mode") == wanted and (r.get("reset") or r.get("written_off")):
            say(_t("Your collection settings were rebuilt and some went back to their defaults. Open the UI to check them."), "warn")
            return
        if isinstance(r, dict) and r.get("collect_rate_mode") == wanted:
            say(_t("Collection speed set to Maximum — applies from the next pass.") if wanted == "maximum"
                else _t("Collection speed set to the 500 kbit/s target — applies from the next pass."))
            return
    say(_t("That did not go through. Do it in the UI."), "warn")


def withdraw(state: PanelState) -> None:
    """Close whichever question is open, unanswered."""
    state.stop_confirm_until = state.ask_until = 0.0


def do_action(action: str, state: PanelState, snap: Snapshot, port: int, url: str, now: float,
              *, fetch: Fetch = api, opener: Callable[[str], bool] = open_ui, log: ActivityLog | None = None) -> str | None:
    """Apply one action; "confirm" is the yes to the question that is open, and does nothing without one. Returns "log" to show the server's messages, else None. Pure apart from fetch/opener. What an action did is
    both the notice above the buttons and a line in the activity log."""
    began = time.monotonic()

    def say(text: str, style: str = "normal") -> None:
        state.notice, state.notice_until = text, now + (time.monotonic() - began) + 8.0  # from when it is said: a read may take seconds
        if log is not None:
            log.add(text, style, at=now)

    stop_asked, control_asked = state.stop_confirm_until > now, state.ask_until > now
    withdraw(state)
    if action == "open":
        say(_t("Opening the UI in your browser...") if opener(url) else _tf("Could not open a browser. Open this address yourself: {url}",
                                                                              url=url))
    elif action == "pause":
        r = fetch(port, "POST", "/api/scheduler/stop", {})
        if isinstance(r, dict) and "_error" not in r:
            say(_t("Collection paused and the app is offline. To resume, open the UI (it asks before going online)."))
        else:
            say(_t("Pause did not go through. Try again, or use the UI."), "warn")
    elif action == "stop":
        state.stop_confirm_until, state.asked_at = now + STOP_CONFIRM_S, now
    elif action == "confirm" and stop_asked:
        r = fetch(port, "POST", "/api/system/shutdown", {"confirm": True})
        if isinstance(r, dict) and "_error" not in r:
            state.stop_sent = True
            say(_t("Stopping the app... running jobs end now."), "warn")
        elif isinstance(r, dict) and r.get("_error") == 409:  # row 1627: a wipe or its overwrite runs, and a stop would cut it short
            say(_t("The app is erasing data or overwriting free disk space. Stop it when that has finished."), "warn")
        else:
            say(_t("The stop did not go through. Close this window or press Ctrl-C to stop the app."), "warn")
    elif action == "confirm":
        if control_asked:
            do_control(state.ask, state, snap, port, url, now, fetch=fetch, opener=opener, say=say, confirmed=True)
    elif action == "log":
        return "log"
    elif action == "speed":
        do_speed(port, fetch, say)
    else:
        do_control(action, state, snap, port, url, now, fetch=fetch, opener=opener, say=say)
    return None


KEYS = {"o": ("open",), "p": ("pause",), "l": ("log",), "s": ("stop",), "m": ("speed",),
        "a": ("halt-pause",), "r": ("resume",), "x": ("cancel", "halt"), "+": ("earlier",), "-": ("later",)}


def key_action(ch: int, buttons: list[Button], mouse: tuple[int, int] | None = None) -> str | None:
    """Map a key (or a click at ``mouse`` = (x, y)) to an action the current buttons offer. Anything else is "other"."""
    offered = {b.action for b in buttons}
    if mouse is not None:
        for b in buttons:
            if b.hit(*mouse):
                return b.action
        return "other"
    if 0 <= ch < 256:
        for a in KEYS.get(chr(ch).lower(), ()):
            if a in offered:
                return a
    return "other"


def scroll_by(ch: int, page: int) -> int | None:
    """How far a key moves the log back (+) or forward (-); None when the key does not scroll. Home/End are the two ends."""
    if curses is None:
        return None
    return {
        curses.KEY_UP: 1, curses.KEY_DOWN: -1, curses.KEY_PPAGE: page, curses.KEY_NPAGE: -page,
        curses.KEY_HOME: 10**9, curses.KEY_END: -(10**9),
    }.get(ch)


def pid_alive(pid: int | None) -> bool:
    """Whether a process with this pid exists. NEVER ``os.kill`` on Windows: there it terminates the process instead of testing it.
    The one probe for every platform is ``src/pid_probe.py`` (row 98)."""
    if not pid:
        return True
    from src.pid_probe import pid_alive as _probe

    return bool(_probe(pid))


class ServerProcess:
    """The server the panel watches, pinned by IDENTITY where psutil allows: its pid AND its start time, read once when the panel starts.
    ``psutil.Process.is_running`` compares the start time again, so a pid the system handed to another program after the server ended
    reads as gone, never as the server. Where it cannot be pinned (no pid, no psutil, access refused), ``pinned`` is False and the plain
    pid test is used, with the long-silence rule as the backstop (see :func:`server_silent_too_long`)."""

    def __init__(self, pid: int | None) -> None:
        self.pid = pid
        self.pinned = False
        self.ended = False
        self._proc: Any = None
        if not pid:
            return
        try:
            import psutil

            self._proc = psutil.Process(pid)
            self.pinned = True
        except ImportError:
            pass
        except Exception as exc:  # noqa: BLE001 - psutil.NoSuchProcess: it has ended already; AccessDenied: fall back to the pid test
            if type(exc).__name__ == "NoSuchProcess":
                self.ended = True

    def alive(self) -> bool:
        if self.ended:
            return False
        if self._proc is not None:
            try:
                import psutil

                return bool(self._proc.is_running() and self._proc.status() != psutil.STATUS_ZOMBIE)
            except _Stop:
                raise
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ in ("NoSuchProcess", "ZombieProcess"):
                    return False
                return pid_alive(self.pid)  # AccessDenied or anything else: the plain test
        return pid_alive(self.pid)


def _console_ctrl_c() -> None:
    """Windows: with the mouse on, the console may deliver Ctrl-C to curses as key 3 instead of a break (the console's input mode is
    shared with the server, which runs in the same window since R658). Send the break to every process of this console, the server
    and the panel included, so Ctrl-C still stops the app as the footer says."""
    with contextlib.suppress(Exception):
        import ctypes

        ctypes.windll.kernel32.GenerateConsoleCtrlEvent(0, 0)  # type: ignore[attr-defined]  # CTRL_C_EVENT to the whole console


class _Stop(Exception):
    """Raised by the signal handler so a blocking read (a key, the log view) ends at once and curses.wrapper restores the terminal."""


_STYLES = ("title", "ok", "warn", "dim", "button", "normal", "date", "chosen")


def _attrs() -> dict[str, int]:
    assert curses is not None
    a = dict.fromkeys(_STYLES, curses.A_NORMAL)
    a["title"] = curses.A_BOLD | curses.A_REVERSE
    a["dim"] = curses.A_DIM
    a["date"] = curses.A_DIM
    a["chosen"] = curses.A_BOLD | curses.A_REVERSE
    if curses.has_colors():
        with contextlib.suppress(CursesError):
            curses.use_default_colors()
        pairs = {"ok": curses.COLOR_GREEN, "warn": curses.COLOR_YELLOW, "button": curses.COLOR_CYAN, "title": curses.COLOR_CYAN}
        for i, (name, color) in enumerate(pairs.items(), start=1):
            try:
                curses.init_pair(i, color, -1)
                a[name] = curses.color_pair(i) | (curses.A_BOLD if name in ("warn", "title") else 0)
            except CursesError:
                pass
        a["title"] |= curses.A_REVERSE
    a["button"] |= curses.A_REVERSE
    return a


def _draw(scr: Any, lines: list[Line], buttons: list[Button], attrs: dict[str, int], full: bool, clear: bool = False) -> None:
    """Draw one frame. Only what changed reaches the terminal; ``full`` writes every row again, over anything else printed on the screen,
    WITHOUT erasing it first (``clear()`` erased the window once a second, which was half of the flicker reported on 2026-12-27).
    ``clear`` erases: for the first frame of a screen only."""
    assert curses is not None
    h, w = scr.getmaxyx()
    if clear:
        scr.clear()
    else:
        scr.erase()
        if full:
            if IS_WINDOWS:  # PDCurses compares even a "redrawn" row with what it believes is shown; its clear() rewrites without erasing
                scr.clearok(True)
            else:
                scr.redrawwin()
    for y, (text, style) in enumerate(lines[: h]):
        with contextlib.suppress(CursesError):
            # Clipped in terminal CELLS (L.clip/L.pad); addnstr's count is in characters, so it is given the clipped text's length.
            if style == "title":  # the title bar spans the width
                bar = L.pad(text, max(w - 1, 0))
                scr.addnstr(y, 0, bar, len(bar), attrs["title"])
            else:
                text = L.clip(text, max(w - 1, 0))
                scr.addnstr(y, 0, text, len(text), attrs.get(style, 0))
    for b in buttons:
        if b.row < h and b.col + b.width < w:
            with contextlib.suppress(CursesError):
                scr.addstr(b.row, b.col, f"[ {b.label} ]", attrs["button"])
    scr.refresh()


def _show_log(scr: Any, server: ServerProcess, stopping: list[bool] | None = None, release: Callable[[], None] = lambda: None) -> bool:
    """Step out of the panel: the terminal shows the server's own output again until ANY key (it was Enter, which a click never sends,
    so a click on "Show log" read as the panel vanishing). POSIX only (on Windows the panel runs in the server's window). Returns False
    when the server ended meanwhile, so the panel ends instead of waiting on a key nobody presses: the launcher waits for this process
    before it reports how the server ended. ``release`` asks the server for the lines it held: called once the panel's own screen is left,
    because lines written on that one go with it (they were never seen; audit of 2026-12-28, V-2)."""
    assert curses is not None
    import select
    import termios
    import tty
    from termios import error as TermiosError

    curses.endwin()
    fd = sys.stdin.fileno()
    saved = None
    # cbreak BEFORE the prompt: endwin() leaves the terminal in line mode, and a key pressed as soon as the prompt shows used to land
    # there (echoed, waiting for Enter) or be discarded by setcbreak's flush, so the view did not return on it (a CI flake, 2026-11-13).
    with contextlib.suppress(TermiosError, OSError):
        saved = termios.tcgetattr(fd)
        tty.setcbreak(fd)  # one key, no Enter; ISIG stays, so Ctrl-C is still the terminal's stop
    # Every way out goes back through curses first: curses.wrapper calls endwin() again when the panel ends, and a second endwin()
    # without a refresh between them fails, which read as "the panel could not start" right above the launcher's own message.
    back = True
    try:
        # Inside the try: a write that fails (the terminal hung up) still restores the terminal's own mode below.
        sys.stdout.write("\n--- " + _t("The server's own messages appear below as it prints them. Press any key to return to the panel.")
                         + " ---\n\n")
        sys.stdout.flush()
        release()
        while True:
            if not server.alive() or (stopping is not None and stopping[0]):
                back = False
                break
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                if not os.read(fd, 64):
                    back = False  # end of input: no terminal to come back to
                break
    finally:
        if saved is not None:
            with contextlib.suppress(TermiosError, OSError):
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        with contextlib.suppress(CursesError):
            scr.clear()
            scr.refresh()
    return back


def server_silent_too_long(server_pid: int | None, *, ever: bool, now: float, last_ok: float, started: float) -> bool:
    """Whether a server whose identity could NOT be pinned has been silent long enough that the panel should end (its pid may now be
    another program's). Never used for a pinned server, nor with no pid at all: silence is shown there, never acted on (R658)."""
    if server_pid is None:
        return False
    return (now - last_ok > GONE_WITH_PID_S) if ever else (now - started > NEVER_ANSWERED_WITH_PID_S)


def silent_message(url: str) -> str:
    """What the panel says as it ends because the app stopped answering (it cannot tell a hung app from one that is gone)."""
    return "\n" + _tf("The app has not answered for a while, so the panel closed. If Open Omniscience is still running, open {url} "
                      "in the browser.", url=url) + "\n"


@dataclass
class Session:
    """What outlives one curses screen: an error inside the panel redraws it with the same log and the same state."""
    port: int
    url: str
    server: ServerProcess
    stopping: list[bool] = field(default_factory=lambda: [False])
    messages: bool = not IS_WINDOWS  # whether the server's own messages reach this window
    activity: ActivityLog = field(default_factory=ActivityLog)
    watcher: Watcher = field(default_factory=Watcher)
    state: PanelState = field(default_factory=PanelState)
    snap: Snapshot = field(default_factory=Snapshot)
    started: float = field(default_factory=time.monotonic)
    last_ok: float = 0.0
    jobs_read_at: float = 0.0
    drawn: bool = False
    #: The language (R665): the code the browser last reported (None: none, or not readable), when it is read next, and the code of
    #: the right-to-left notice already written, so it is said once per switch and not at every read.
    lang_reported: str | None = None
    lang_next: float = 0.0
    lang_code: str = L.DEFAULT
    rtl_noted: str = ""


def apply_language(session: Session, reported: str | None, env: dict[str, str] | None = None) -> None:
    """Choose the panel's language from what the browser reported (R665) and say once when a right-to-left one stays in English.
    Lines already in the log keep the language they were written in: the log is append-only (R658)."""
    session.lang_reported = reported
    tr, note = L.choose(reported, env)
    set_language(tr)
    session.lang_code = tr.code
    if note and session.rtl_noted != note:
        session.activity.add(note, "dim")
        session.rtl_noted = note
    elif not note:
        session.rtl_noted = ""


def read_reported_language(port: int, fetch: Fetch = api) -> tuple[bool, str | None]:
    """``(answered, code)``: whether the app answered the question, and the interface language the browser last reported (None when
    none was). A failed read (locked, timed out, an error) is ``(False, None)``, so the caller keeps the language it has rather than
    flipping to the fallback on a transient fault. A read only: the route is read-only and the lock gate answers for a locked app, so
    nothing is unlocked or woken to answer it (R665)."""
    r = fetch(port, "GET", "/api/ai/interface-language")
    if not isinstance(r, dict) or "_error" in r:
        return False, None
    lang = r.get("lang")
    return True, (lang or None) if isinstance(lang, str) else None


def refresh(session: Session, now_mono: float, fetch: Fetch = api) -> None:
    """One read of the app, its lines appended to the log (kept anchored while the reader has scrolled back)."""
    before_snap = session.snap
    session.snap = snap = take_snapshot(session.port, fetch)
    if snap.jobs_known:
        session.jobs_read_at = time.time()
    elif before_snap.jobs and not snap.locked:
        # A read the busy app did not answer: the last rows stay, with the time they were read, rather than vanish and come back.
        snap.jobs, snap.jobs_at = before_snap.jobs, session.jobs_read_at
    if snap.fetched_bytes is not None and before_snap.fetched_bytes is not None and snap.fetched_at and before_snap.fetched_at:
        got, span = snap.fetched_bytes - before_snap.fetched_bytes, snap.fetched_at - before_snap.fetched_at
        if got > 0 and span >= 1:  # less than nothing: the app started again and counts from zero
            for job in snap.jobs:  # the collector's own bytes: a dump, a map or a model is not in them, so this is that row's rate
                if job.kind == "collect" and job.state == "running" and snap.jobs_at is None:
                    job.rate = got / span
    if snap.reachable:
        session.last_ok = now_mono
        if now_mono >= session.lang_next:
            session.lang_next = now_mono + LANG_RECHECK_S
            answered, reported = read_reported_language(session.port, fetch)
            if answered and reported != session.lang_reported:
                apply_language(session, reported)
    before = session.activity.total
    for text, style in session.watcher.observe(session.snap, now_mono):
        session.activity.add(text, style)
    if session.state.scroll:
        session.state.scroll += session.activity.total - before


def _tell_window(session: Session, word: str) -> None:
    """Say on the health read whether this panel draws the window it shares with the server. Nothing is said by a panel that only watches
    an app started elsewhere: that window is not this one."""
    if _WINDOW[0] is None:
        return
    _WINDOW[0] = word
    api(session.port, "GET", "/api/health", timeout=1.0)


def _question(state: PanelState, now: float) -> bool:
    """Whether a question is open and on the screen, whole."""
    return state.question_shown and max(state.stop_confirm_until, state.ask_until) > now


def run(scr: Any, session: Session) -> int:
    assert curses is not None
    with contextlib.suppress(CursesError):
        curses.curs_set(0)
    scr.keypad(True)
    scr.timeout(250)
    wheel_up = getattr(curses, "BUTTON4_PRESSED", 0)
    wheel_down = getattr(curses, "BUTTON5_PRESSED", 0)
    try:
        # ONE event per click: the press only. With press, release and click all in the mask (and mouseinterval 0), one physical
        # click arrived as two events, and the second answered the question the first had asked (Opus read, 8 Nov). The wheel is two
        # other buttons, so it adds no event to a click.
        curses.mousemask(curses.BUTTON1_PRESSED | wheel_up | wheel_down)
        curses.mouseinterval(0)
    except CursesError:
        pass
    attrs = _attrs()
    state = session.state
    next_fetch = 0.0
    next_repaint = 0.0
    clear = True  # the first frame of a screen, and the one after its size changed or the server's messages were shown
    buttons: list[Button] = []
    before: Any = None  # where the buttons and the jobs were in the last frame, and when that last changed
    moved_at = 0.0
    last_ch, last_at = -1, 0.0  # the last key read, and when keys were last read or dropped
    yes_at = -KEY_REPEAT_S  # when the yes key was last seen, whatever came after it: one held down since before the question answers nothing
    withdrew = -1  # the key that withdrew the last question, until another comes: held down, it does not go on to act
    while not session.stopping[0]:
        now = time.monotonic()
        if not session.server.alive():
            return 0
        full = False
        # No read while a question is open (STOP_CONFIRM_S at most): it would freeze the screen and drop the answer typed meanwhile. The
        # control reads its job again before it sends anything.
        if now >= next_fetch and max(state.stop_confirm_until, state.ask_until) <= time.time():
            repeating = now - last_at < KEY_QUIET_S
            refresh(session, now)
            if repeating:
                last_at = time.monotonic()  # a key held down across the read is still that key
            if time.monotonic() - now > 1.0:  # keys typed into a frozen screen were not answering anything it showed
                with contextlib.suppress(CursesError):
                    curses.flushinp()
                last_at = time.monotonic()
            snap = session.snap
            if state.stop_sent and not snap.reachable and session.server.pid is None:
                return 0  # a panel that only watches an app its own Stop has ended
            if not snap.reachable and not session.server.pinned and server_silent_too_long(
                    session.server.pid, ever=session.watcher.ever, now=now, last_ok=session.last_ok, started=session.started):
                return SILENT_EXIT
            next_fetch = now + (REFRESH_BUSY_S if (snap.busy or not snap.reachable) else REFRESH_IDLE_S)
        if now >= next_repaint:
            full, next_repaint = True, now + REPAINT_S
        h, w = scr.getmaxyx()
        lines, buttons = build_screen(session.snap, w, state, session.url, time.time(), log=session.activity,
                                      starting=not session.watcher.ever, height=h, silent_for=session.watcher.silent_for(now),
                                      watched=bool(session.server.pid), windows=not session.messages)
        there = ([(b.action, b.row, b.col) for b in buttons], state.job_lines)
        if there != before:
            before, moved_at = there, time.monotonic()
        _draw(scr, lines, buttons, attrs, full, clear)
        clear = False
        session.drawn = True
        ch = scr.getch()
        if ch == -1:
            continue
        if IS_WINDOWS and ch == 3:
            _console_ctrl_c()
            continue
        since = time.monotonic() - last_at
        same = ch == last_ch
        withdrew = withdrew if same else -1
        pressed = time.time()
        last_ch, last_at = ch, time.monotonic()
        click = None
        if ch == curses.KEY_MOUSE:
            try:
                _id, x, y, _z, bstate = curses.getmouse()
            except CursesError:
                continue
            if wheel_up and bstate & wheel_up:
                state.scroll += 3
                continue
            if wheel_down and bstate & wheel_down:
                state.scroll = max(0, state.scroll - 3)
                continue
            if not bstate & curses.BUTTON1_PRESSED:
                continue
            if time.monotonic() - moved_at < KEY_QUIET_S:
                continue  # clicked on the screen as it was before this one: the button under it may be another by now
            click = (x, y)
        elif ch == curses.KEY_RESIZE:
            if IS_WINDOWS:  # PDCurses reports the new size only after resize_term; ncurses does it on its own
                with contextlib.suppress(CursesError, AttributeError):
                    curses.resize_term(0, 0)
            clear = True
            continue
        else:
            step = scroll_by(ch, state.log_rows)
            if step is not None:  # scrolling is reading, not answering: it leaves a question as it is
                state.scroll = max(0, state.scroll + step)
                continue
        yes = click is None and 0 <= ch < 256 and chr(ch).lower() == CONFIRM_KEY
        yes_held = yes and last_at - yes_at < KEY_REPEAT_S
        yes_at = last_at if yes else yes_at
        if _question(state, pressed):
            if 0 <= pressed - state.asked_at < KEY_QUIET_S or yes_held or (click is None and same and since < KEY_QUIET_S):
                pass  # sooner than it could be read (a double click), or a key held down: it stays open
            elif yes:
                do_action("confirm", state, session.snap, session.port, session.url, pressed, log=session.activity)
                next_fetch = time.monotonic() + 0.5
            else:  # anything else withdraws it and does nothing more
                withdraw(state)
                withdrew = ch
            with contextlib.suppress(CursesError):  # what was typed meanwhile, or the letters after the Esc of a key this terminal does not know
                curses.flushinp()
            last_at = time.monotonic()
            continue
        if ch in (9, getattr(curses, "KEY_BTAB", -2), 27):  # Tab and Shift-Tab go through the jobs, Esc lets go
            withdraw(state)
            if ch == 27:
                state.chosen = None
                with contextlib.suppress(CursesError):  # a key this terminal's description does not know arrives as Esc and letters: not controls
                    curses.flushinp()
            else:
                choose(session.snap, state, 1 if ch == 9 else -1)
                if time.monotonic() - moved_at < KEY_QUIET_S:  # typed for the list as it was: another job may be chosen now than was meant
                    with contextlib.suppress(CursesError):
                        curses.flushinp()
            continue
        action = key_action(ch, buttons, click)
        if action is None:
            continue
        if action == "other":
            withdraw(state)
            if click is not None:
                key = state.job_lines.get(click[1])
                state.chosen = next((j.key for j in session.snap.jobs if j.key == key and job_controls(j, session.snap.jobs)), state.chosen)
            continue
        slow_repeat = action in ("speed", "open") or ch == withdrew
        if click is None and same and (ch == withdrew or action not in ("earlier", "later")) and since < (KEY_REPEAT_S if slow_repeat else KEY_QUIET_S):
            continue  # a key held down
        result = do_action(action, state, session.snap, session.port, session.url, pressed, log=session.activity)
        if action == "stop" and state.stop_confirm_until:
            state.scroll = 0  # the question is at the bottom, beside the newest lines
        with contextlib.suppress(CursesError):
            curses.flushinp()  # what was typed while it was being done
        last_at = time.monotonic()
        next_fetch = time.monotonic() + 0.5 if action not in ("open", "log", "speed") else next_fetch
        if result == "log":
            # The server writes what it held back, and its next lines as they come.
            if not _show_log(scr, session.server, session.stopping, lambda: _tell_window(session, "messages")):
                return 0
            _tell_window(session, "drawing")
            clear = True
    return 0


def _recent(times: list[float], now: float) -> list[float]:
    """The failure times inside the restart window. A frame of its own: a filtered comprehension inside main()'s try would leave its
    back-edge outside the cleanup (src/utils/interrupts.py; tests/test_loop_heads_reach.py). Not imported from there, so the panel
    keeps importing nothing of the app but HELD_ENV_VARS."""
    return [f for f in times if now - f < RESTART_WINDOW_S]


def _terminal_mode() -> Any:
    """How the terminal reads its keys, before the panel changes it (None where there is no such thing: Windows, no terminal)."""
    with contextlib.suppress(Exception):
        import termios

        return termios.tcgetattr(sys.stdin.fileno())
    return None


def _keep_the_terminal() -> None:
    """A program that is no longer in the terminal's foreground is stopped (SIGTTOU), or refused, when it puts the terminal back: a launcher
    that a Ctrl-C ended first gave the terminal to the shell while the panel was still restoring it (V-3). Ignored, the restore goes through."""
    with contextlib.suppress(AttributeError, OSError, ValueError):
        signal.signal(signal.SIGTTOU, signal.SIG_IGN)


def _put_back(mode: Any) -> None:
    """Leave the terminal as it was found, whatever curses managed to undo: its screen, then how it reads keys."""
    _keep_the_terminal()
    if curses is not None:
        with contextlib.suppress(Exception):
            if not curses.isendwin():
                curses.endwin()
    if mode is not None:
        with contextlib.suppress(Exception):
            import termios

            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, mode)


def main(argv: list[str] | None = None) -> int:
    global RULE
    p = argparse.ArgumentParser(prog="python -m src.tui.panel", description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=int(os.environ.get("OO_PORT") or 8000))
    p.add_argument("--server-pid", type=int, default=None, help="end the panel when this process ends (the launcher's server)")
    p.add_argument("--no-messages", action="store_true", help="the server's messages do not reach this window: do not offer to show them")
    p.add_argument("--url", default="", help="the address Open UI opens (defaults to the loopback address and port)")
    for name in HELD_ENV_VARS:  # first: nothing the panel starts (a browser) may inherit them, and it never needs them itself
        os.environ.pop(name, None)
    args = p.parse_args(argv)
    url = loopback_url(args.url, args.port)
    if curses is None:
        print("The terminal panel needs Python's curses module"
              + (" (on Windows: pip install windows-curses)." if IS_WINDOWS else "."), file=sys.stderr)
        return 3
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return 3
    with contextlib.suppress(locale.Error):
        locale.setlocale(locale.LC_CTYPE, "")  # curses draws the terminal's own characters only after this
    enc = (getattr(sys.stdout, "encoding", "") or "").lower().replace("-", "")
    RULE = "─" if enc.startswith("utf") else "-"
    session = Session(port=args.port, url=url, server=ServerProcess(args.server_pid), messages=not (args.no_messages or IS_WINDOWS))
    _WINDOW[0] = "drawing" if args.server_pid and not args.no_messages else None
    apply_language(session, None)  # the terminal's own language until the app says which one the person chose (R665)
    session.activity.add(_t("Panel started. It stays here while the app runs; the lines below are what happened, newest last."), "dim")

    def _end(_sig: int, _frame: Any) -> None:
        # The panel only restores the terminal and ends. A Ctrl-C reaches the server and the launcher on its own (one SIGINT to the
        # whole foreground group), so nothing is forwarded from here: a second signal is what once made uvicorn skip its teardown.
        if session.stopping[0]:
            return  # a second signal (TERM after Ctrl-C, HUP as the window closes) must not cut the terminal's restore short
        session.stopping[0] = True
        _keep_the_terminal()
        raise _Stop

    mode = _terminal_mode()
    # The panel is a process of its own, started by the launcher and imported by no server code (tests/test_event_loop_signal_exemption.py).
    for sig in (signal.SIGINT, signal.SIGTERM, *([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])):
        with contextlib.suppress(OSError, ValueError):
            signal.signal(sig, _end)
    failures: list[float] = []
    try:
        while True:
            try:
                code = curses.wrapper(run, session)
            except _Stop:
                raise
            except Exception as exc:  # noqa: BLE001 - the panel redraws itself rather than leave the window to the server's output
                if session.stopping[0]:  # asked to end: what failed is curses putting the terminal back, which is done below
                    return 0
                _put_back(mode)
                if not session.drawn and isinstance(exc, CursesError):
                    _tell_window(session, "messages")
                    print(_tf("The terminal panel could not start ({error}). The app keeps running.", error=type(exc).__name__),
                          file=sys.stderr)
                    return 3
                t = time.monotonic()
                failures = [*_recent(failures, t), t]
                if len(failures) > RESTARTS_MAX:
                    _tell_window(session, "messages")  # the window is the server's again, and its held lines may say why
                    print("\n" + _tf("The terminal panel stopped after repeated errors ({error}). The app keeps running: open {url} "
                                      "in the browser.", error=type(exc).__name__, url=url) + "\n", file=sys.stderr, flush=True)
                    return PANEL_FAILED
                # The class only, never the message: an exception's text can carry what the panel read.
                session.activity.add(_tf("The panel hit an error ({error}) and redrew itself.", error=type(exc).__name__), "warn")
                time.sleep(0.5)
                continue
            break
    except _Stop:
        return 0
    finally:
        session.stopping[0] = True  # a signal that comes now must not cut the restore short
        _put_back(mode)
    if code == SILENT_EXIT:
        _tell_window(session, "messages")
        print(silent_message(url), flush=True)
    return int(code)


if __name__ == "__main__":
    sys.exit(main())
