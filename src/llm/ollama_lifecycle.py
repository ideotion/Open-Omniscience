"""Ollama lifecycle: is it INSTALLED, is it RUNNING, and can we launch it?

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field report 2026-07-29: "Ollama and vLLM installations should be detectable even
when they have not been started. A 'launch' button would then be made available to
the user to start either service."

vLLM already had this shape (``vllm_lifecycle.is_installed`` is a pure filesystem
check, so it answers truthfully while the server is down, and ``start()`` exists).
Ollama had NEITHER half:

  * the only Ollama predicate anywhere in the availability path was an HTTP probe of
    the RUNNING daemon (``OllamaClient.is_available``), so a stopped-but-installed
    Ollama was indistinguishable from an absent one -- ``backend.py``'s own docstring
    already named this as a known gap;
  * ``installer.ollama_present()`` (a ``shutil.which`` check) DID exist, but nothing
    outside the installer's own status payload ever called it, so the two halves of
    the answer were never combined;
  * and nothing in ``src/`` started an Ollama server at all (no ``ollama serve``, no
    systemctl, no launchctl) -- the red AI pill's "click to start" could only ever
    start vLLM and fell through silently for Ollama.

This module supplies the missing half and is deliberately NARROWER than its vLLM
sibling, because the two are not symmetric: vLLM is installed BY this app into a venv
it owns, whereas Ollama is a system-wide binary that is very often already managed by
systemd/launchd. See ``stop`` (absent, on purpose) below.

AIRPLANE MODE: starting the daemon is ALLOWED while the kill switch is engaged, and
that is a deliberate reading of the existing split rather than an exception to it.
The ruled position is that loopback generate/list are permitted offline while
pull/remove are refused, because a pull's egress happens inside the separate Ollama
process where the in-process socket guard cannot see it. ``ollama serve`` binds a
loopback port; it is the thing that makes the permitted offline inference possible at
all, so refusing to start it would make that allowance unusable exactly when it
matters. The honest caveat -- that Ollama is a separate process outside this app's
socket guard -- is the same one the pull refusal already rests on, and is surfaced to
the user rather than assumed.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger("llm.ollama_lifecycle")

# How long ``start`` waits for the daemon to answer before reporting back. A cold
# Ollama start is typically well under a second; this is generous enough not to
# report a false negative and short enough not to hang a UI click.
_READY_TIMEOUT_S = 12.0
_READY_POLL_S = 0.25
#: How long the liveness probe waits for the loopback CONNECT, apart from the reply. A listening daemon's port is accepted by
#: the kernel in well under a millisecond however busy the daemon is, so this only ever cuts short the case with nothing
#: listening: on Windows a refused loopback connect is retried by the stack and takes about 2 s to fail (row 141), which every
#: probe of an absent daemon paid in full. The reply itself keeps the caller's whole ``timeout``: a daemon that is up but slow
#: to answer (loading a model) is still reported running.
_PROBE_CONNECT_S = 0.5

#: The daemon THIS process spawned, or None. Ownership is the whole basis on which
#: ``stop`` is allowed to exist at all (see its docstring and the note at the foot of
#: this file), so it is tracked rather than inferred: a PID discovered by scanning for
#: an ``ollama`` process would be indistinguishable from the operator's own.
_proc: subprocess.Popen | None = None


def end_children() -> None:
    """The emergency wipe: kill the daemon THIS process started, without waiting (row 1337). Any other daemon is not ours to stop."""
    from src.safety.children import kill_tree

    kill_tree(_proc)


class OllamaLifecycleError(RuntimeError):
    """A launch could not even be attempted (not installed / already running is NOT
    this -- that is a normal, reported outcome)."""


def binary_path() -> str | None:
    """Absolute path of the ``ollama`` binary, or None when it is not on PATH.

    This is the INSTALLED question, and it is answered without touching the network
    or the daemon -- which is the entire point: it stays truthful while the server
    is stopped. A binary that an install stopped by the switch to protected mode may have left half unpacked is not
    reported until an install finishes (R765).
    """
    from src.llm.install_transport import ollama_install_interrupted

    path = shutil.which("ollama")
    return None if path is None or ollama_install_interrupted(path) else path


def is_installed() -> bool:
    return binary_path() is not None


def configured_url() -> str:
    """The address the app talks to Ollama at: ``OO_OLLAMA_URL``, else the loopback default.

    Read exactly the way ``OllamaClient`` reads it, so the lifecycle and the client never judge
    two different addresses (a set-but-empty value is refused by both).
    """
    return os.getenv("OO_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")


def refusal() -> str | None:
    """Why the configured Ollama address is refused, or ``None`` when it is on this computer (row 234).

    The SAME rule every local-AI call obeys (``src.llm.ollama._loopback_refusal``, which
    ``_require_loopback`` raises), as a sentence a caller can show. Without it, an
    ``OO_OLLAMA_URL`` naming another computer read as "not running", and the Launch button
    started a local ``ollama serve`` that the app would then never talk to.
    """
    from src.llm.ollama import _loopback_refusal

    return _loopback_refusal(configured_url(), setting="OO_OLLAMA_URL")


def bind_address() -> str:
    """The ``OLLAMA_HOST`` a daemon this app starts listens on: the configured loopback host and port (R771).

    Exactly the address ``OllamaClient`` will connect to -- the port defaults the way an ``http(s)://`` URL does, because
    that is the port the client uses -- so the daemon is reachable by the app and by nothing off this computer. An
    inherited ``OLLAMA_HOST`` (``0.0.0.0`` would put the daemon on the local network) is never passed through.

    Raises :class:`OllamaLifecycleError` for an address that is not on this computer, whose port cannot be read or is 0
    (a random port the app would never find, so every Launch would orphan another daemon), or whose scheme is not
    ``http`` (Ollama serves no TLS); the caller spawns nothing then. Alias names such as ``ip6-localhost`` never get
    here: the loopback rule refuses them and names the literal to use (R767), so no daemon is started on a name the hosts
    file may lack and DNS could answer with a network address (security read of R771). ``localhost`` itself
    is passed as a name on purpose (Plan, 2026-11-21): the client resolves it too and R767 checks the connected address is
    loopback, and pinning it to 127.0.0.1 could split the daemon from the client on a machine whose localhost is IPv6.
    """
    refused = refusal()
    if refused is not None:
        raise OllamaLifecycleError(refused)
    bind, problem = _bind_or_problem()
    if problem is not None:
        raise OllamaLifecycleError(problem)
    return bind


def _bind_or_problem() -> tuple[str, str | None]:
    """``(OLLAMA_HOST, None)``, or ``("", why it cannot be served)`` for an address that already passed the loopback rule.

    Returns the reason rather than raising it, so :func:`launch_refusal` can say it without reusing an exception's text."""
    from urllib.parse import urlparse

    parsed = urlparse(configured_url())
    try:
        port = parsed.port
    except ValueError:
        return "", "OO_OLLAMA_URL has a port that is not a number from 0 to 65535, so Ollama was not started."
    if parsed.scheme.lower() != "http":
        return "", (
            "OO_OLLAMA_URL must start with http:// for an Ollama this app starts (Ollama serves no TLS), so it was not started."
        )
    if port is None:
        port = 80  # the port the client itself uses for an http:// address with none
    if port == 0:
        return "", (
            "OO_OLLAMA_URL has port 0, which would start Ollama on a random port the app never finds, so it was not started."
        )
    host = parsed.hostname or "127.0.0.1"
    return (f"[{host}]:{port}" if ":" in host else f"{host}:{port}"), None


def is_running(*, timeout: float = 2.0) -> bool:
    """Live loopback probe of the daemon. Mirrors ``vllm_lifecycle.is_running``:
    never inferred from a tracked subprocess handle, because the daemon is usually
    NOT ours (systemd/launchd, or a terminal the operator opened).

    An address on another computer is answered False WITHOUT building a client (row 234):
    nothing is contacted, and :func:`refusal` says why, so the False is never the only word."""
    if refusal() is not None:
        return False
    try:
        from src.llm.ollama import OllamaClient

        return OllamaClient(timeout=timeout, connect_timeout=_PROBE_CONNECT_S).is_available()
    except Exception:  # noqa: BLE001 - a probe must never crash a caller
        return False


def owns_daemon() -> bool:
    """True when the running daemon is one THIS process spawned and it is still alive.

    Deliberately narrow. An ``ollama`` process found by scanning the process table
    could equally be systemd's, launchd's, or one the operator started in a terminal
    they are using for something else -- and nothing about the process itself
    distinguishes those from ours. So ownership is only ever claimed for a handle we
    hold, and every other case is reported as not-ours rather than guessed at.
    """
    return _proc is not None and _proc.poll() is None


_PROC = Path("/proc")
_UNITS = Path("/etc/systemd/system")


def system_service() -> dict | None:
    """The Ollama that Linux runs as a background service, or ``None`` when there is no sign of one.

    Ollama's own installer sets this up, whether it was run from the app or by hand: a system user named ``ollama`` runs the
    daemon from every start of the computer, with its models in that user's folder. The app cannot stop it, and the person may
    not be able to read its models (field report 2026-12-27), so the panel says what it is and how to end it.

    Read from the process list and from systemd's own links, with no command run and nothing sent. ``user`` is the other user
    a daemon runs as (``None`` when none runs now), ``at_boot`` whether it is set to start with the computer.
    """
    if not sys.platform.startswith("linux"):
        return None
    user = None
    try:
        for comm in _PROC.glob("[0-9]*/comm"):
            try:
                if comm.read_text(encoding="utf-8", errors="replace").strip() == "ollama" and (uid := comm.stat().st_uid) != os.getuid():
                    user = _user_name(uid)
                    break
            except OSError:
                continue  # that process ended meanwhile
    except OSError:
        user = None
    try:
        at_boot = any(os.path.lexists(wants / "ollama.service") for wants in _UNITS.glob("*.wants"))
    except OSError:
        at_boot = False
    if user is None and not at_boot:
        return None
    return {"user": user, "at_boot": at_boot, "stop_command": "sudo systemctl disable --now ollama" if at_boot else None}


def _user_name(uid: int) -> str:
    import pwd

    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def state() -> dict:
    """The three-way answer the UI needs, in ONE payload.

    ``installed`` and ``running`` are INDEPENDENT facts, and the combination that
    used to be unrepresentable -- installed True, running False -- is precisely the
    one that now earns a Launch button. ``can_launch`` is derived here rather than in
    the frontend so the rule lives in one place.
    """
    installed = is_installed()
    refused = refusal()
    running = is_running()
    return {
        "installed": installed,
        "running": running,
        "path": binary_path(),
        # Row 234: an OO_OLLAMA_URL on another computer is refused, said with its reason, and is
        # never launchable -- a local daemon would serve an address the app does not use.
        "refused": refused,
        "can_launch": installed and not running and refused is None,
        # OURS to stop, or the machine's? Published because it is the difference
        # between a control that will work and one that will honestly refuse, and a
        # caller that has to try the call to find out will show a button that does
        # nothing on most machines.
        "owned": owns_daemon(),
        "can_stop": owns_daemon() and running,
    }


def start(*, wait: bool = True, timeout: float = _READY_TIMEOUT_S) -> dict:
    """Launch ``ollama serve`` as a detached background process.

    Idempotent by probe, not by bookkeeping: if the daemon already answers we report
    ``started: False, reason: "already running"`` and spawn nothing. That matters
    because the daemon is frequently started by systemd rather than by us, so an
    ownership flag would be wrong more often than right.

    Returns a dict; raises :class:`OllamaLifecycleError` only when the launch could
    not be ATTEMPTED (address refused, binary absent, or the spawn itself failed).

    THE ADDRESS IS CHECKED FIRST (row 234). With ``OO_OLLAMA_URL`` naming another computer
    the app never talks to a local daemon, so spawning ``ollama serve`` here would start a
    process nothing uses; the refusal is raised, with its reason, before anything runs. The
    address the daemon will listen on (R771, :func:`bind_address`) is read only once a daemon is
    known to be needed: one that already answers is reported as running whatever the address
    would need to start a new one.
    """
    refused = refusal()
    if refused is not None:
        raise OllamaLifecycleError(refused)
    path = binary_path()
    if path is None:
        raise OllamaLifecycleError(
            "Ollama is not installed (no 'ollama' binary on PATH). Install it first."
        )
    if is_running():
        return {"started": False, "reason": "already running", "path": path}
    bind = bind_address()  # an unreadable port, port 0 or a non-http scheme: nothing is spawned

    # Detached, output discarded. stdout/stderr go to DEVNULL rather than a pipe on
    # purpose: nothing reads them, and an unread pipe fills its buffer and wedges the
    # daemon -- the same reason vllm_lifecycle spawns with DEVNULL.
    #
    # OLLAMA_MODELS points the daemon at the app's own model folder (2026-08-04
    # maintainer ask), so a model pulled through a daemon WE started lands inside the
    # app directory instead of ~/.ollama. It reaches only daemons we spawn -- a
    # systemd/launchd one has its own environment and keeps its own store, which
    # ``model_store.store_report()`` reports rather than papers over. An operator who
    # set OLLAMA_MODELS themselves keeps their value untouched.
    from src.llm.model_store import launch_env

    global _proc
    env = launch_env()
    # R671: a daemon this app starts refuses Ollama's cloud models itself (remote inference and web search), whatever the
    # operator's environment says, so a cloud model name cannot forward a prompt off this computer through it. A daemon the
    # operator runs keeps its own setting; OllamaClient refuses those models before any request either way.
    env["OLLAMA_NO_CLOUD"] = "1"
    # R771: the daemon listens only where the app will talk to it, on this computer -- never an inherited OLLAMA_HOST.
    env["OLLAMA_HOST"] = bind
    # Nor an inherited OLLAMA_ORIGINS: "*" there would let any web page open in the browser call this daemon and read the
    # answers (models, prompts, pulls, deletes). The app calls it from the server, so Ollama's own default is all it needs.
    env.pop("OLLAMA_ORIGINS", None)
    from src.safety.children import WIPED, may_start

    if not may_start():
        raise OllamaLifecycleError(WIPED)
    try:
        popen_kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": env,
        }
        if hasattr(os, "setsid"):
            # Own process group, so the daemon outlives this app's own shutdown
            # signal -- a server the user launched should not die because they
            # later stopped the app.
            popen_kwargs["start_new_session"] = True
        _proc = subprocess.Popen([path, "serve"], **popen_kwargs)  # noqa: S603  # nosec B603 # fixed argv, absolute path from shutil.which, no shell
        if not may_start():
            end_children()  # a wipe came in between: no job may hand it text any more (row 1337)
    except OSError as exc:
        log_failure(_LOG, "could not launch 'ollama serve'", exc, level=logging.WARNING)
        # A fixed phrase, not the exception's words: it reaches the HTTP 409 detail; the log keeps the detail.
        raise OllamaLifecycleError("could not launch 'ollama serve' (see the log)") from None

    if not wait:
        return {"started": True, "ready": False, "path": path, "note": "not waited for"}

    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if is_running():
            return {"started": True, "ready": True, "path": path}
        time.sleep(_READY_POLL_S)

    # Spawned but not answering yet. Reported HONESTLY rather than as a success:
    # the caller shows "launching…" and re-polls, instead of claiming a ready server
    # the user would then find unreachable.
    _LOG.info("ollama serve spawned but not reachable within %.1fs", timeout)
    return {
        "started": True,
        "ready": False,
        "path": path,
        "note": (
            f"launched, but the daemon did not answer within {timeout:.0f}s -- it may "
            "still be starting. Re-check in a moment."
            + (
                f" It was asked to listen on port {bind.rsplit(':', 1)[1]}, and a port below 1024 usually needs"
                " administrator rights: give OO_OLLAMA_URL a port such as 11434."
                if int(bind.rsplit(":", 1)[1]) < 1024
                else ""
            )
        ),
    }


def launch_refusal() -> str | None:
    """Why :func:`start` would refuse to launch a daemon, or ``None``: the row-234 refusal, else :func:`bind_address`'s
    (an unreadable port, port 0, a non-http scheme) unless a daemon already answers, which ``start()`` reports as running.

    For a caller that gives something up before it starts Ollama (``arbitration.hand_gpu_to`` releases vLLM's card), so
    it can refuse before giving anything up rather than after."""
    refused = refusal()
    if refused is not None:
        return refused
    _bind, problem = _bind_or_problem()
    if problem is None or is_running():
        return None
    return problem


def release_vram(*, timeout: float = 8.0) -> dict:
    """Ask Ollama to release every model it is holding in memory, WITHOUT stopping it.

    THE POINT: on a single-GPU machine both backends want the same card, and nothing
    sequenced them -- so a vLLM start would size its budget for an 8 GB card while
    Ollama sat on 4 of those gigabytes, and die (field report 2026-08-05). This is the
    release half of that fix.

    IT IS NOT A ``stop()``, and the distinction is the whole reason this is allowed to
    exist beside the comment below. Killing a daemon this app usually does not own is
    out of bounds; asking a running daemon to drop model RESIDENCY is a request it
    already exposes, is reversed by Ollama itself on the next request, and costs at
    worst one model-load latency. Nothing the operator started is stopped.

    Returns what was actually released -- names and the VRAM each held -- so the caller
    can report a real number rather than "freed some memory". An unreachable or
    uninstalled Ollama is a clean no-op with a stated reason, never an error: the
    post-condition wanted is "Ollama is not holding the card", and that already holds.
    """
    refused = refusal()
    if refused is not None:  # row 234: nothing on this computer to ask, and the reason is said -- before "not installed"
        return {"released": [], "reason": refused, "attempted": False}
    if not is_installed():
        return {"released": [], "reason": "Ollama is not installed", "attempted": False}
    try:
        from src.llm.ollama import OllamaClient

        client = OllamaClient(timeout=timeout)
        if not client.is_available():
            return {"released": [], "reason": "Ollama is not running", "attempted": False}
        loaded = client.loaded_models()
        if not loaded:
            return {"released": [], "reason": "Ollama was holding nothing", "attempted": True}
        released: list[dict] = []
        for entry in loaded:
            if client.unload(entry["model"]):
                released.append(entry)
        return {
            "released": released,
            "attempted": True,
            "reason": None if released else "Ollama declined to unload",
        }
    except Exception as exc:  # noqa: BLE001 - a courtesy release must never block a start
        log_failure(_LOG, "could not ask Ollama to release VRAM", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the Settings > Models toast (PR #1956); the log keeps the detail.
        return {"released": [], "reason": "Ollama could not be asked to unload (see the log)", "attempted": True}


def stop(*, timeout: float = 10.0) -> dict:
    """Stop a daemon THIS process started. Refuses, by name, to touch any other.

    THE RULING THIS NARROWS RATHER THAN REVERSES. There was no ``stop`` here for a
    stated reason: an Ollama daemon is usually a system service or the operator's own
    terminal process, shared with everything else on the machine, and killing it would
    reach outside anything this app owns. That reasoning is about a daemon we did not
    start, and it still holds for one -- so the refusal is kept and made explicit
    instead of being expressed as an absent function.

    What changed is that the automated bench (2026-08-10) has to hand one GPU from one
    backend to the other, which needs an answer to "stop holding the card". For a
    daemon we spawned, terminating our own subprocess is that answer. For every other
    daemon it is NOT, and :func:`release_vram` is -- it drops model residency through
    an API Ollama already exposes, costs at worst one model load, and stops nothing the
    operator started. Callers that want the card free should ask for THAT; this exists
    so a bench that started its own daemon can tidy up after itself.

    Never raises: a stop that cannot be made is a reported outcome, not an error.
    """
    global _proc
    if not owns_daemon():
        refused = refusal()
        if refused is not None:  # row 234: nothing was contacted, so "not running" would be a claim never measured
            return {"stopped": False, "owned": False, "running": False, "refused": refused, "reason": refused}
        running = is_running()
        return {
            "stopped": False,
            "owned": False,
            "running": running,
            "reason": (
                "this Ollama daemon was not started by this app (it is a system service "
                "or the operator's own process), so stopping it is not ours to do. To "
                "free the GPU without stopping anything, use release_vram()."
                if running
                else "no Ollama daemon is running"
            ),
        }
    proc = _proc
    if proc is None:  # pragma: no cover - owns_daemon() just proved otherwise
        # Not an assert: those vanish under `python -O`, and this project has already
        # had to convert a set of them for exactly that reason.
        return {"stopped": False, "owned": False, "reason": "no tracked daemon"}
    try:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    except OSError as exc:
        log_failure(_LOG, "could not stop the Ollama daemon this app started", exc, level=logging.INFO)
        # A fixed phrase, not the exception's words: this reason reaches the Settings > Models toast (PR #1956).
        return {"stopped": False, "owned": True, "reason": "the Ollama daemon this app started could not be stopped (see the log)"}
    _proc = None
    return {"stopped": True, "owned": True}
