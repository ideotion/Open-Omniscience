"""The data drive: noticing when the folder the corpus lives in goes away.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE ASK (maintainer, 2026-09-29, ruled R86): the first-launch data-location step lets the
corpus live on a drive other than the one the app is installed on. A drive can be
unplugged. When it is, the app must record the disconnection where diagnostics can find
it later, give the operator 30 seconds to plug it back, and then shut itself down cleanly
with a second 30-second countdown.

THREE PIECES, all stdlib and all local (no network, no score):

1. **A marker.** The chooser writes ``.oos-volume`` (a random id) into the folder it
   creates and records the same id as ``OO_DATA_VOLUME_ID`` in ``oo.env``. The id is what
   tells "the drive is back" from "a different drive is mounted at the same path". An
   install that never chose a folder has no id and none of this runs.

2. **A boot guard** (:func:`guard_data_dir`, called by ``src.paths.data_dir``). Before this
   module, ``data_dir()`` created a missing folder with ``mkdir(parents=True)``: an app
   started with the drive unplugged made an EMPTY folder on the internal disk where the
   mount point was and booted as a fresh install, with new keys, beside nothing. Now a
   missing folder is never created. At boot, the server serves a small "your data drive is
   not connected" page instead and re-executes itself when the marker is back; anywhere
   else it raises :class:`src.paths.DataVolumeMissing`.

3. **A watchdog** (:class:`VolumeMonitor`). Every two seconds it reads the marker; two
   misses in a row (so a drive that is slow to answer once is not an alarm), or one miss
   right after a disk error on the database, start the sequence: record, pause
   collection, 30 s to reconnect, 30 s to shut down. A drive that comes back in either
   window makes the app RESTART rather than resume in place, because the database
   engine is fixed at import (see ``src/safety/data_location.py`` for why a live rebind
   cannot reach every holder); an encrypted install then asks for its passphrase again.

The incident log lives on the INTERNAL disk, under the per-user state folder, because
the one place it cannot go is the drive that just disappeared.
"""

from __future__ import annotations

import functools
import hmac
import html
import ipaddress
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger("safety.data_volume")

MARKER_NAME = ".oos-volume"
ENV_ID = "OO_DATA_VOLUME_ID"

#: The two windows the maintainer named (R86), in seconds.
RECONNECT_SECONDS = 30
SHUTDOWN_SECONDS = 30
#: How often the watchdog and the boot page look for the marker.
POLL_SECONDS = 2.0
#: Consecutive misses before the watchdog calls it a disconnection.
MISSES_TO_TRIGGER = 2
#: The incident log keeps the newest lines only; a flapping drive must not grow it forever.
_INCIDENT_KEEP = 200


# --------------------------------------------------------------------------- #
#  The marker
# --------------------------------------------------------------------------- #


def expected_id() -> str | None:
    return (os.getenv(ENV_ID) or "").strip() or None


def configured_folder() -> Path | None:
    raw = os.getenv("OO_DATA_DIR")
    return Path(raw).expanduser() if raw else None


def watched() -> bool:
    """Only a folder the chooser marked is watched: an install without an id is untouched."""
    return expected_id() is not None and configured_folder() is not None


def write_marker(folder: Path) -> str:
    """Write a fresh marker into ``folder`` and return its id (atomic, 0600)."""
    vid = secrets.token_hex(8)
    body = json.dumps(
        {
            "id": vid,
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "what": (
                "Open Omniscience data-drive marker. The app checks this id to know its "
                "data drive is connected. Deleting it makes the app wait for the drive."
            ),
        },
        indent=2,
    )
    tmp = folder / (MARKER_NAME + ".tmp")
    tmp.write_text(body + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, folder / MARKER_NAME)
    return vid


def read_marker_id(folder: Path) -> str | None:
    try:
        data = json.loads((folder / MARKER_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    vid = data.get("id") if isinstance(data, dict) else None
    return vid if isinstance(vid, str) else None


def probe() -> dict[str, Any]:
    """Is the marked folder there, with the right marker? Never creates anything.

    ``state``: ``unwatched`` (no chosen folder) · ``ok`` · ``missing`` (the folder or its
    marker cannot be read) · ``mismatch`` (a marker with another id: a different drive).
    """
    folder, want = configured_folder(), expected_id()
    if folder is None or want is None:
        return {"state": "unwatched"}
    try:
        present = folder.is_dir()
    except OSError:
        present = False
    if not present:
        return {"state": "missing", "detail": "the folder cannot be found"}
    got = read_marker_id(folder)
    if got is None:
        return {"state": "missing", "detail": "the folder's marker cannot be read"}
    if got != want:
        return {"state": "mismatch", "detail": "the marker belongs to a different drive"}
    return {"state": "ok"}


# --------------------------------------------------------------------------- #
#  The incident log (internal disk)
# --------------------------------------------------------------------------- #


def incident_log_path() -> Path:
    base = os.getenv("XDG_STATE_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".local" / "state"
    return root / "open-omniscience" / "data-volume-incidents.jsonl"


def record_incident(event: str, **fields: Any) -> None:
    """Append one line; best-effort, never raises (a recorder is never in the way)."""
    line = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "event": event, "pid": os.getpid()}
    line.update(fields)
    path = incident_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        lines.append(json.dumps(line, sort_keys=True))
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines[-_INCIDENT_KEEP:]) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        log_failure(_LOG, f"could not record the data-drive incident {event}", exc, level=logging.WARNING)
    _LOG.warning("data drive: %s %s", event, fields)


def read_incidents(limit: int = 50) -> list[dict[str, Any]]:
    try:
        raw = incident_log_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for ln in raw[-limit:]:
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def last_disconnect_since(started_at: str | None) -> dict[str, Any] | None:
    """The newest ``disconnected`` incident at or after ``started_at`` (ISO), if any.

    The session sentinel lives ON the drive, so a session that ended because the drive
    went away could not write its own ending; this is the witness that can.
    """
    for rec in reversed(read_incidents(_INCIDENT_KEEP)):
        if rec.get("event") != "disconnected":
            continue
        if started_at and str(rec.get("at", "")) < started_at[:19]:
            return None
        return rec
    return None


def report() -> dict[str, Any]:
    """The diagnostics-bundle member: current state + the incident log."""
    return {
        "watched": watched(),
        "probe": probe(),
        "monitor": MONITOR.snapshot(),
        "incident_log": str(incident_log_path()),
        "incidents": read_incidents(),
        "method": (
            "The chosen data folder holds a marker file with a random id that oo.env also "
            "records; the watchdog reads it every 2 s and calls two misses in a row (or one "
            "after a database disk error) a disconnection. The log lives on the internal disk."
        ),
    }


def recorded_elsewhere(folder: Path) -> bool:
    """``oo.env`` records another folder than ``folder``: its drive id is that folder's, so an erase of ``folder`` keeps it."""
    from src.launch_env import DATA_DIR, read, same_folder
    from src.safety.data_location import env_file_path

    try:
        named = read(env_file_path()).get(DATA_DIR)
    except (OSError, ValueError):
        return True  # not known whose id it is: kept, so that no other drive is ever taken for this one
    return bool(named) and not same_folder(str(named), folder)


def forget_volume_id() -> None:
    """Drop the id from ``oo.env`` and the environment (after a deliberate wipe, so the
    next start makes a fresh folder instead of waiting for a drive that was erased)."""
    os.environ.pop(ENV_ID, None)
    try:
        from src.safety.data_location import env_file_path, write_env_file

        env = env_file_path()
        if not env.exists():
            return
        kept = [ln for ln in env.read_text(encoding="utf-8").splitlines() if not ln.startswith(f"export {ENV_ID}=")]
        # temp, fsync, replace (never in place): a cut-short write would leave launch.sh sourcing a
        # truncated file that names no data folder (audit recheck P4, 2026-11-13)
        write_env_file(env, "\n".join(kept) + ("\n" if kept else ""))
    except OSError as exc:
        log_failure(_LOG, f"could not remove {ENV_ID} from oo.env", exc, level=logging.WARNING)


# --------------------------------------------------------------------------- #
#  The boot guard
# --------------------------------------------------------------------------- #

_BOOT_CHECKED = False
#: Set once the server has booted (lifespan); after that a missing folder raises.
_BOOTED = False


def _is_server_launch() -> bool:
    """True for ``open-omniscience`` / ``open-omniscience serve`` / ``python -m src.api.main``."""
    argv = list(getattr(sys, "orig_argv", sys.argv))
    prog = Path(sys.argv[0]).name if sys.argv else ""
    rest = sys.argv[1:]
    serving = not rest or rest[0] == "serve"
    return serving and (prog.removesuffix(".exe") == "open-omniscience" or "src.api.main" in argv)


def mark_booted() -> None:
    global _BOOTED
    _BOOTED = True


def guard_data_dir(folder: Path) -> None:
    """Called by ``data_dir()`` for a chosen folder. Raises ``DataVolumeMissing`` rather
    than letting the folder be created; at boot, serves the waiting page instead."""
    from src.paths import DataVolumeMissing

    global _BOOT_CHECKED
    if not watched():
        return
    if not _BOOT_CHECKED:
        _BOOT_CHECKED = True
        state = probe()
        if state["state"] != "ok":
            if not _BOOTED and _is_server_launch():
                wait_for_volume(state)   # never returns: re-executes or exits
            raise DataVolumeMissing(f"data drive not available at {folder}: {state.get('detail')}")
        return
    try:
        present = folder.is_dir()
    except OSError:
        present = False
    if not present:
        MONITOR.poke("data_dir() found the folder gone")
        raise DataVolumeMissing(f"data drive not available at {folder}")


def _restart_process(*, wait: bool = False) -> None:
    """Re-execute this same command line (same pid, so the launcher keeps holding it). Windows cannot replace a process: there the
    waiting page (``wait``), which holds nothing, runs the app as its child and ends with it, and a running app raises, so its
    caller shuts it down (the person starts it again)."""
    argv = list(getattr(sys, "orig_argv", [sys.executable, *sys.argv]))
    sys.stdout.flush()
    sys.stderr.flush()
    # The passphrases this process was started with left its environment at start (``take_from_environment``), and the process
    # that replaces it needs them to open the corpus as this one did: exactly those, handed to the program that IS this one and
    # to no other. (A key typed into the unlock page is not among them: it is in memory, and a restart asks for it again.)
    from src.launch_env import READ_MARK
    from src.monitoring.secret_scrub import taken_environment

    env = {**os.environ, **taken_environment()}
    env.pop(READ_MARK, None)  # a fresh start of the app reads the record again (a folder already in the environment stays)
    if os.name == "nt":
        if not wait:
            raise OSError("Windows cannot replace a running process")
        import subprocess  # nosec B404

        child = subprocess.Popen([sys.executable, *argv[1:]], env=env)  # noqa: S603  # nosec B603 # this same command line
        while True:
            try:
                os._exit(child.wait())
            except KeyboardInterrupt:  # Ctrl-C reaches the app too: it is given its time to stop
                continue
    os.execve(sys.executable, [sys.executable, *argv[1:]], env)


#: Row 1217: how many Accept-Language entries are looked at (a browser sends a handful; a long header is not a loop of file checks).
_ACCEPT_PARTS_MAX = 8


@functools.lru_cache(maxsize=1)
def _locale_codes() -> frozenset[str]:
    """Row 1217: the two-letter codes the locales folder holds, listed once; only these reach ``_locale_strings``, so a
    request naming codes with no file cannot push the real ones out of its cache."""
    root = Path(__file__).resolve().parents[1] / "static" / "locales"
    try:
        return frozenset(f.stem for f in root.glob("*.json") if len(f.stem) == 2 and f.stem.isascii() and f.stem.isalpha())
    except OSError:
        return frozenset()


@functools.lru_cache(maxsize=16)
def _locale_strings(code: str) -> dict[str, str] | None:
    """Row 1217: one locale file's strings, read once per process (the waiting server answers every refused request in the
    reader's language, so a refusal must not re-read a megabyte of JSON). ``None`` when there is no such file or it cannot
    be read. ``code`` is two ASCII letters (checked by the caller), so it names a file in the locales folder and nowhere else."""
    f = Path(__file__).resolve().parents[1] / "static" / "locales" / f"{code}.json"
    if not f.is_file():
        return None
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {k: v for k, v in data.items() if isinstance(v, str)}


def _locale_map(accept: str) -> tuple[str, dict[str, str]]:
    """The UI's own locale files, picked from Accept-Language (English fallback). Row 1217: a language code is two ASCII
    letters or it is skipped (``/x`` or ``c:`` named a file outside the locales folder), and only the first entries count."""
    for part in (accept or "").split(",")[:_ACCEPT_PARTS_MAX]:
        code = part.split(";")[0].strip().lower()[:2]
        if not (len(code) == 2 and code.isascii() and code.isalpha()):
            continue
        if code == "en":
            return "en", {}
        if code not in _locale_codes():
            continue
        strings = _locale_strings(code)
        if strings is not None:
            return code, strings
    return "en", {}


def waiting_page(state: dict[str, Any], accept: str = "", nonce: str = "") -> str:
    lang, tr = _locale_map(accept)

    def t(s: str) -> str:
        return tr.get(s, s)

    folder = str(configured_folder() or "")
    from src.safety.data_location import env_file_path

    body = t(
        "Open Omniscience keeps its data in {path}, and that folder cannot be found. "
        "Connect the drive that holds it. This page checks again every few seconds and "
        "opens the app as soon as the drive is back."
    ).replace("{path}", folder)
    extra = ""
    if state.get("state") == "mismatch":
        extra = t("The drive at this path is not the one this app set up: its marker file does not match.")
    wiped = t(
        "If you deleted this folder on purpose, remove the OO_DATA_DIR and OO_DATA_VOLUME_ID "
        "lines from {env} to start with a new, empty corpus."
    ).replace("{env}", str(env_file_path()))
    rtl = ' dir="rtl"' if lang == "ar" else ""
    e = html.escape
    return (
        f'<!doctype html><html lang="{e(lang)}"{rtl}><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="3">'
        f"<title>{e(t('Your data drive is not connected'))} · FOOS</title>"
        "<style>body{font-family:system-ui,sans-serif;background:#111418;color:#e8e6e3;"
        "max-width:40rem;margin:10vh auto;padding:0 16px;line-height:1.5}"
        "h1{font-size:1.4rem}code{word-break:break-all}.cav{color:#eab44e}"
        "button{font:inherit;padding:.4rem 1rem;margin-top:1rem}</style></head><body>"
        f"<h1>{e(t('Your data drive is not connected'))}</h1><p>{e(body)}</p>"
        + (f'<p class="cav">{e(extra)}</p>' if extra else "")
        + f"<p><small>{e(wiped)}</small></p>"
        f'<form method="post" action="/quit"><input type="hidden" name="nonce" value="{e(nonce)}">'
        f'<button type="submit">{e(t("Quit"))}</button></form>'
        "</body></html>"
    )


_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_QUIT_BODY_MAX = 1024
_QUIT_REFUSED = (
    "Refused: Quit is accepted only from this page (its own address, Origin and page value). "
    "Reload the page and try again; if it keeps failing, stop the app from its terminal."
)
_HOST_REFUSED = (
    "Refused: this server answers only at the address and port it was started on (shown in its terminal; by default "
    "http://127.0.0.1:8000), over plain http."
)
_BODY_REFUSED = "Refused: the request's length was missing, invalid or too long for a Quit."
_QUIT_DONE = "Open Omniscience has stopped."


def _said(text: str, accept: str) -> bytes:
    """Row 1217: one of the waiting server's fixed answers in the reader's language, as its page is (the UI's own locale
    files, picked from Accept-Language; English when the language has no file or the file lacks the sentence)."""
    return _locale_map(accept)[1].get(text, text).encode("utf-8")


def _new_nonce() -> str:
    """Row 1120: the waiting page's Quit nonce, made fresh at each start (never stored, logged or put in a URL)."""
    return secrets.token_urlsafe(24)


def _is_wildcard_bind(bound: str) -> bool:
    """True for a bind on every interface (an empty host, or an unspecified address such as 0.0.0.0 or ::)."""
    if not bound:
        return True
    try:
        return ipaddress.ip_address(bound).is_unspecified
    except ValueError:
        return False


def _host_allowed(host_header: str | None, bound_host: str, bound_port: int) -> str | None:
    """Row 1120: the Host header, lowered, when it names this server; else ``None``.

    The port must be the bound one (a Host without a port means 80, as browsers send it). A loopback bind answers to the
    loopback names; a wildcard bind (``OO_HOST=0.0.0.0`` or ``::``) to the loopback names and to any IP address literal, never to
    an unlisted DNS name, so a page that rebinds a name of its own to this address is refused; any other bind to its own address.
    Every bind also answers to the names the operator listed in ``OO_ALLOWED_HOSTS`` (the app's own Host guard reads the same
    list), but here only on the bound port over plain http: the app ignores the port, so a listed name behind a proxy on another
    port reaches the app and not this page."""
    if not host_header:
        return None
    value = host_header.strip().lower()
    if value.startswith("["):
        name, closed, rest = value[1:].partition("]")
        if not closed or (rest and not rest.startswith(":")):
            return None
        if ":" not in name:
            return None  # brackets hold an IPv6 address only
        port_s = rest[1:] if rest else "80"
    elif value.count(":") == 1:
        name, _, port_s = value.rpartition(":")
    elif ":" not in value:
        name, port_s = value, "80"
    else:
        return None
    if not (port_s.isascii() and port_s.isdigit() and len(port_s) <= 5 and int(port_s) == bound_port):
        return None
    bound = bound_host.strip("[]").lower()
    listed = {e.strip().lower() for e in os.getenv("OO_ALLOWED_HOSTS", "").split(",") if e.strip()}
    if name in listed or f"[{name}]" in listed:
        return value
    if _is_wildcard_bind(bound):
        if name in _LOOPBACK_NAMES:
            return value
        try:
            ipaddress.ip_address(name)
        except ValueError:
            return None
        return value
    names = ({bound} | _LOOPBACK_NAMES) if bound in _LOOPBACK_NAMES else {bound}
    return value if name in names else None


def _quit_allowed(host_header: str | None, origin: str | None, body: bytes, bound_host: str, bound_port: int, nonce: str) -> bool:
    """Row 1120 (Plan, R696): the waiting page's ``POST /quit`` ends the process, so it is accepted only from the page itself.

    All three must hold: (a) the Host header names this server (:func:`_host_allowed`); (b) an ``Origin`` is SENT and equals
    ``http://`` + that Host (a missing Origin is refused: a modern browser sends one on a form POST, since this page sets no
    Referrer-Policy that would make it ``null``); (c) the form's hidden ``nonce``, made fresh at each start, matches
    (constant-time). A page the user merely visits can send the POST but cannot read the nonce, and its Origin is not this
    server's. The limit: a program on this computer, a browser extension allowed on this address, or, on a wildcard bind, any
    device that can reach it can read the page and send the same request; this stops other web pages."""
    value = _host_allowed(host_header, bound_host, bound_port)
    if value is None or not origin:
        return False
    if origin.strip().lower() != "http://" + value:
        return False
    from urllib.parse import parse_qs

    try:
        given = parse_qs(body.decode("ascii"), max_num_fields=4).get("nonce", [""])[0]
    except (UnicodeDecodeError, ValueError):
        return False
    return bool(nonce) and hmac.compare_digest(given.encode("ascii", "replace"), nonce.encode("ascii"))


def _waiting_handler(current: dict[str, Any], quit_flag: threading.Event, bound_host: str, bound_port: int, nonce: str):
    """The waiting page's request handler (a factory, so tests drive it without the never-returning wait loop)."""

    class _Handler(BaseHTTPRequestHandler):
        timeout = 5  # a client that declares a body and never sends it does not hold a thread

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            if _host_allowed(self.headers.get("Host"), bound_host, bound_port) is None:
                # Row 1120: a name rebound to this address reads neither the page (its nonce) nor the drive's state.
                self._send(403, _said(_HOST_REFUSED, self.headers.get("Accept-Language", "")), "text/plain; charset=utf-8")
                return
            if self.path.startswith("/api/"):
                # 200 so the launcher opens the browser at once rather than after 20 s.
                body = json.dumps({"status": "waiting_for_data_drive", "data_volume": current["state"]["state"]})
                self._send(200 if self.path.startswith("/api/health") else 503, body.encode(), "application/json")
                return
            page = waiting_page(current["state"], self.headers.get("Accept-Language", ""), nonce)
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/quit":
                self._send(404, b"", "text/plain")
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if not 0 <= length <= _QUIT_BODY_MAX:
                self._send(403, _said(_BODY_REFUSED, self.headers.get("Accept-Language", "")), "text/plain; charset=utf-8")
                return
            body = self.rfile.read(length) if length else b""
            if not _quit_allowed(self.headers.get("Host"), self.headers.get("Origin"), body, bound_host, bound_port, nonce):
                self._send(403, _said(_QUIT_REFUSED, self.headers.get("Accept-Language", "")), "text/plain; charset=utf-8")
                return
            self._send(200, _said(_QUIT_DONE, self.headers.get("Accept-Language", "")), "text/plain; charset=utf-8")
            quit_flag.set()

        def log_message(self, *_a: Any) -> None:
            return

    return _Handler


def _bind_address(host: str) -> str:
    """Row 1176: the address to bind for ``OO_HOST`` (an IPv6 literal may be written in brackets, as in a URL)."""
    return host.strip().strip("[]")


def _url_netloc(host: str, port: int) -> str:
    """Row 1177: ``host:port`` as a URL writes it: an IPv6 literal goes in brackets (``[::1]:8000``), or the address is ambiguous."""
    bind = _bind_address(host)
    return f"[{bind}]:{port}" if ":" in bind else f"{bind}:{port}"


class _WaitingServerV6(ThreadingHTTPServer):
    """Row 1176: the waiting page's IPv6 server. IPv6 only (``IPV6_V6ONLY``), like the app's own server: asyncio sets that
    option on every IPv6 listening socket, so ``OO_HOST=::`` never answers IPv4 there, and the waiting page must not either."""

    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        if hasattr(socket, "IPPROTO_IPV6") and hasattr(socket, "IPV6_V6ONLY"):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


def _server_class(host: str) -> type[ThreadingHTTPServer]:
    """Row 1176: ``ThreadingHTTPServer`` binds IPv4 only, so an IPv6 bind (``OO_HOST=::1`` or ``::``) failed as if the port
    were taken and the page never showed; an IPv6 literal (bare or in brackets) gets the IPv6-only server."""
    return _WaitingServerV6 if ":" in _bind_address(host) else ThreadingHTTPServer


def _waiting_server(host: str, port: int, handler: Any) -> ThreadingHTTPServer:
    """Row 1176: the waiting page's server on the app's own address (see ``_server_class``)."""
    return _server_class(host)((_bind_address(host), port), handler)


def wait_for_volume(state: dict[str, Any]) -> None:
    """Serve the waiting page on the app's own address until the marker is back, then
    re-execute; the Quit button exits (row 1120: only from this page). Never returns."""
    record_incident("boot_without_drive", path=str(configured_folder()), detail=state.get("detail"))
    host = os.getenv("OO_HOST", "127.0.0.1")
    port = int(os.getenv("OO_PORT", "8000"))
    current = {"state": state}
    quit_flag = threading.Event()
    _Handler = _waiting_handler(current, quit_flag, host, port, _new_nonce())

    try:
        server = _waiting_server(host, port, _Handler)
    except OSError:
        server = None   # the port is taken; keep waiting without a page
        _LOG.warning("the data drive at %s is not connected; waiting for it", configured_folder())
    if server is not None:
        threading.Thread(target=server.serve_forever, name="oo-drive-page", daemon=True).start()
        _LOG.warning("the data drive is not connected; see http://%s/", _url_netloc(host, port))
    while True:
        if quit_flag.wait(POLL_SECONDS):
            record_incident("boot_wait_quit")
            if server is not None:
                server.shutdown()
            os._exit(0)
        current["state"] = probe()
        if current["state"]["state"] == "ok":
            record_incident("boot_drive_found")
            if server is not None:
                server.shutdown()
                server.server_close()
            _restart_process(wait=True)


# --------------------------------------------------------------------------- #
#  The runtime watchdog
# --------------------------------------------------------------------------- #


class VolumeMonitor:
    """ok → reconnect (30 s) → shutdown (30 s) → closing; a returned drive → restarting."""

    def __init__(
        self,
        *,
        probe_fn=probe,
        pause_fn=None,
        restart_fn=None,
        exit_fn=None,
        clock=time.monotonic,
    ) -> None:
        self._probe = probe_fn
        self._pause = pause_fn or _pause_writers
        self._restart = restart_fn or _restart_after_reconnect
        self._exit = exit_fn or _shut_down
        self._clock = clock
        # Re-entrant: recording a disconnection can reach data_dir(), whose guard pokes
        # this monitor back from the same thread (found live, as a hung API, 2026-09-29).
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.phase = "ok"
        self.deadline: float | None = None
        self.misses = 0
        self.last_ok_at: str | None = None
        self.detected_by: str | None = None
        self._reconnect_recorded = False
        self._restart_failure_logged = False

    # -- public ---------------------------------------------------------------

    def start(self) -> bool:
        if not watched() or (self._thread is not None and self._thread.is_alive()):
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="oo-data-volume", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()

    def poke(self, reason: str) -> None:
        """A disk error somewhere is corroboration: one failed probe is enough."""
        if not watched():
            return
        # Never waits: if the watchdog is busy, it is already looking.
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self.phase != "ok":
                return
            if self._probe()["state"] != "ok":
                self._trigger(reason)
        finally:
            self._lock.release()

    def close_now(self) -> bool:
        with self._lock:
            if self.phase not in ("reconnect", "shutdown"):
                return False
            self._close("closed by the operator")
            return True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            left = None
            if self.deadline is not None:
                left = max(0, int(round(self.deadline - self._clock())))
            return {"watched": watched(), "phase": self.phase, "seconds_left": left}

    # -- the loop -------------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.wait(POLL_SECONDS):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the watchdog must outlive its own bugs
                log_failure(_LOG, "data-drive watchdog tick failed", exc)

    def tick(self) -> None:
        with self._lock:
            state = self._probe()["state"]
            if state == "unwatched":   # the id was forgotten (a deliberate wipe)
                self.phase, self.deadline, self.misses = "ok", None, 0
                return
            now = self._clock()
            if self.phase == "ok":
                if state == "ok":
                    self.misses = 0
                    self.last_ok_at = datetime.now(UTC).isoformat(timespec="seconds")
                    return
                self.misses += 1
                if self.misses >= MISSES_TO_TRIGGER:
                    self._trigger(f"the marker check failed {self.misses} times in a row ({state})")
                return
            if self.phase in ("reconnect", "shutdown"):
                if state == "ok":
                    during, left = self.phase, self.deadline
                    if not self._reconnect_recorded:
                        record_incident("reconnected", during=during)
                        self._reconnect_recorded = True
                    self.phase, self.deadline = "restarting", None
                    try:
                        self._restart()
                    except Exception as exc:  # noqa: BLE001 - the watchdog must outlive its own bugs
                        # "restarting" with no restart thread is a page that never ends: stay
                        # where we were, and the next tick tries again.
                        # Retried every tick: the first failure of a streak is the warning, the repeats are not,
                        # or a start that keeps failing fills the error ring and pushes out the disconnection.
                        log_failure(
                            _LOG, "data drive: could not start the restart", exc,
                            level=logging.DEBUG if self._restart_failure_logged else logging.WARNING,
                        )
                        self._restart_failure_logged = True
                        self.phase, self.deadline = during, left
                    return
                self._reconnect_recorded = self._restart_failure_logged = False
                if self.deadline is not None and now >= self.deadline:
                    if self.phase == "reconnect":
                        record_incident("shutdown_countdown", seconds=SHUTDOWN_SECONDS)
                        self.phase, self.deadline = "shutdown", now + SHUTDOWN_SECONDS
                    else:
                        self._close("the drive did not come back in time")

    def _trigger(self, reason: str) -> None:
        # The phase moves FIRST, so a poke that re-enters from inside the recording
        # below finds a disconnection already being handled.
        self.detected_by = reason
        self._reconnect_recorded = self._restart_failure_logged = False   # a new disconnection owes its own "reconnected"
        self.phase, self.deadline = "reconnect", self._clock() + RECONNECT_SECONDS
        try:
            # Row 390: every connection on the drive is pinned now, before a disposal or a garbage collection can close one there.
            from src.database.drive_pin import pin_if_gone

            pin_if_gone()
        except Exception:  # noqa: BLE001 - the countdown runs whatever this did
            pass
        record_incident(
            "disconnected",
            path=str(configured_folder()),
            detected_by=reason,
            last_ok_at=self.last_ok_at,
            activity=_activity(),
        )
        try:
            threading.Thread(target=self._pause, name="oo-data-volume-pause", daemon=True).start()
        except Exception as exc:  # noqa: BLE001 - the countdown above is already running; the pause is a courtesy
            # Raising here would leave the phase moved and the writers running, and hand the
            # error to whoever poked (a disk-error handler) instead of the disk error.
            log_failure(_LOG, "data drive: could not start the thread that pauses collection", exc, level=logging.WARNING)

    def _close(self, why: str) -> None:
        self.phase, self.deadline = "closing", None
        try:
            record_incident("shutdown", why=why)
        finally:
            self._exit()  # a broken incident log never keeps a half-alive app running


def _activity() -> dict[str, Any]:
    """What was running, best-effort and without the database (it may be the thing gone)."""
    out: dict[str, Any] = {}
    try:
        from src.scheduler.runner import get_scheduler

        out["collection_running"] = get_scheduler().is_running()
    except Exception:  # noqa: BLE001
        pass
    try:
        from src.scheduler.runner import exclusive_window_open

        out["exclusive_operation"] = bool(exclusive_window_open())
    except Exception:  # noqa: BLE001
        pass
    return out


def _pause_writers() -> None:
    """Stop collection (the same pause a restore or an export takes). Deliberately never
    resumed: the sequence ends in a restart or a shutdown either way."""
    try:
        from src.scheduler.runner import pause_for_exclusive_operation

        pause_for_exclusive_operation()
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "data drive: could not pause collection", exc, level=logging.WARNING)


def _reap() -> None:
    try:
        from src.safety.shutdown import reap_worker_processes_within

        reap_worker_processes_within()  # row 1361: a restart or a stop comes next, whatever this meets
    except Exception:  # noqa: BLE001
        pass


#: The graceful stop's own wait for the background jobs (the lifespan's ``stop_all_jobs(5.0)`` in ``src/api/main.py``).
_JOBS_STOP_DEADLINE_S = 5.0


def _stop_jobs_before_restart() -> None:
    """The graceful stop's job steps, before the execve that skips them (R689 follow-up (4)): every running background job is asked to
    stop and waited for against ONE 5 s deadline, the database is closed to the ones still running, and the pool is disposed. Without it
    the execve ended a job mid-unit and the next open rolled that unit back. Collection was paused when the reconnect window opened.
    Never raises: the restart goes ahead whatever this found."""
    try:
        from src.database.after_shutdown import stop_jobs_and_close

        left = stop_jobs_and_close(_JOBS_STOP_DEADLINE_S)
        if left:
            _LOG.warning("data drive restart: background jobs still running at the restart: %s", ", ".join(left))
    except Exception as exc:  # noqa: BLE001 - the restart goes ahead
        log_failure(_LOG, "data drive restart: could not stop the background jobs", exc, level=logging.WARNING)
    try:
        from src.database.session import dispose_engine

        dispose_engine()
    except Exception as exc:  # noqa: BLE001 - the restart goes ahead
        log_failure(_LOG, "data drive restart: could not dispose the engine", exc, level=logging.DEBUG)


def _restart_after_reconnect() -> None:
    def _go() -> None:
        time.sleep(1.5)   # let the overlay read "restarting" first
        from src.api import control_lane

        control_lane.finish_wipes()  # row 1358: the restart replaces this process, and an emergency wipe under way with it
        _stop_jobs_before_restart()
        _reap()
        try:
            _restart_process()
        except Exception as exc:  # noqa: BLE001 - a failed execve must not leave a half-alive app behind a page that never ends
            # The jobs are refused and the engine disposed by now: say so loudly and shut down instead of running on like that.
            try:
                log_failure(_LOG, "data drive: the restart failed; shutting down instead", exc, level=logging.ERROR)
                record_incident("restart_failed", error=type(exc).__name__)
            except Exception:  # noqa: BLE001 - the shutdown below must happen whatever saying so did  # nosec B110
                pass
            with MONITOR._lock:
                MONITOR._close("the restart after the drive came back failed")

    threading.Thread(target=_go, name="oo-data-volume-restart", daemon=True).start()


def _shut_down() -> None:
    try:
        from src.monitoring.forensics import record_shutdown_phase

        record_shutdown_phase("shutting-down", reason="data drive disconnected")
    except Exception:  # noqa: BLE001 - the sentinel is on the missing drive; expected
        pass
    from src.safety.shutdown import request_shutdown

    request_shutdown(confirm=True, delay=1.0)


MONITOR = VolumeMonitor()
