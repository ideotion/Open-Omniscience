"""R763: the AI install's spawned and clearnet steps refuse protected mode, the same way the app update does.

Each of these steps downloads outside this app's process:
- the Ollama installer script
- ``pip`` / ``uv`` installing vLLM
- the Hugging Face snapshot
- a model pull by the Ollama daemon

None of them goes through the proxy that protected mode routes this app's own requests through, so running one would reveal this
machine's address to those hosts. That would be a silent transport downgrade (the non-negotiable "never silently downgrade
transport"), so the step is refused, with a reason that names why. The update helper's ``git fetch`` is refused the same way
(``src.maintenance.self_update.refuse_offline_or_protected``), and this module reuses that module's rule rather than a second
copy of it: protected mode is chosen, OR the settings cannot be read, which counts as protected (R117).

The in-process steps are NOT refused here. The installer's release lookup and download (``installer.prepare_installer``) go
through ``guarded_session``, which honours the proxy.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

AI_INSTALL_PROTECTED_REFUSAL = (
    "Protected mode is on: the AI install did not start. It downloads over a direct connection, not through your proxy, "
    "which would reveal this machine's address. Switch to standard mode to install, or install by hand through your proxy."
)


#: R766: the refusal when the settings could not be read. Refused all the same (R117), but never said to be protected mode.
AI_INSTALL_SETTINGS_UNREADABLE_REFUSAL = (
    "The settings could not be read, so the AI install did not start: network actions are refused as if protected mode were "
    "on. Unlock the app if it is locked. If the saved choice is damaged, choose the network fetch mode and proxy again in "
    "Settings and save. Then try again."
)


def ai_install_block_reason() -> str | None:
    """``"protected"``, ``"settings_unreadable"`` or ``None``: the update's own :func:`protected_reason` (R766)."""
    from src.maintenance.self_update import protected_reason

    return protected_reason()


def ai_install_refusal() -> str | None:
    """The sentence an AI-install step is refused with, or ``None`` when it may run."""
    from src.maintenance.self_update import BLOCKED_SETTINGS_UNREADABLE

    reason = ai_install_block_reason()
    if reason is None:
        return None
    return AI_INSTALL_SETTINGS_UNREADABLE_REFUSAL if reason == BLOCKED_SETTINGS_UNREADABLE else AI_INSTALL_PROTECTED_REFUSAL


def ai_install_protected() -> bool:
    """True when an AI install step that runs outside this process must be refused: protected mode is chosen, or the settings
    cannot be read (R117). The update's own rule, the one function, so the two refusals cannot drift apart."""
    from src.maintenance.self_update import protected_mode_chosen

    return protected_mode_chosen()


def refuse_if_protected(exc_type: type[Exception]) -> None:
    """Raise ``exc_type(<refusal>)`` when :func:`ai_install_protected`, naming the real reason (R766). Each caller passes its own
    module's error type, so the refusal reaches the user on the path that module already reports through."""
    refusal = ai_install_refusal()
    if refusal is not None:
        raise exc_type(refusal)


# --------------------------------------------------------------------------- #
# R765: switching to protected mode stops an AI install that is already running. #
# --------------------------------------------------------------------------- #
# The refusals above only stop a step from STARTING. A step already running when the operator switches protected mode on (pip
# fetching wheels, the Hugging Face snapshot, the Ollama script, a daemon pull) would go on downloading over the direct
# connection the operator has just chosen to stop using. So the save that turns protected mode on stops them: the mode is written
# first, then each running step is asked to stop (a spawned child is terminated, waited for within a bound, then killed), and no
# later step starts because the refusals above now apply. The save never waits for the install and never fails because of it.

AI_INSTALL_STOPPED_NOTE = (
    "Stopped because protected mode was switched on: this download goes over a direct connection, not through your proxy. "
    "What it had downloaded is not used as finished. Switch protected mode off and start it again to finish."
)
AI_INSTALLER_STOPPED_NOTE = (
    "Stopped because protected mode was switched on: the Ollama installer downloads over a direct connection, not through your "
    "proxy. The install was interrupted and may be incomplete: switch protected mode off and run it again."
)

#: R769: the same stops when the stored settings cannot be read: the choice in force is unknown, so nothing goes on (fail closed).
#: The reason named is the settings, not protected mode (R766).
AI_INSTALL_UNREADABLE_NOTE = (
    "Stopped because the safety settings could not be read: this download goes over a direct connection, and the transport "
    "you chose is unknown until they can be read again. What it had downloaded is not used as finished. Start it again once "
    "they can be read."
)
AI_INSTALLER_UNREADABLE_NOTE = (
    "Stopped because the safety settings could not be read: the Ollama installer downloads over a direct connection, and the "
    "transport you chose is unknown until they can be read again. The install was interrupted and may be incomplete: run it "
    "again once they can be read."
)

#: Row 1026 (R1023): airplane mode, the Stop button and the end of the AI-install window stop a running install the same way.
AI_INSTALL_OFFLINE_NOTE = (
    "Stopped: offline. Airplane mode was switched on, so this download does not go on. What it had downloaded is not used as "
    "finished. Go online and start it again to finish."
)
AI_INSTALLER_OFFLINE_NOTE = (
    "Stopped: offline. Airplane mode was switched on, so the Ollama installer does not go on downloading. The install was "
    "interrupted and may be incomplete: go online and run it again."
)

import threading as _threading  # noqa: E402 - kept beside the R765 block it serves

from src.safety.transport_watch import TransportWatch  # noqa: E402 - row 1026: the install watch's base

_STOP_LOCK = _threading.Lock()
_STOPPED_AT: dict[str, tuple[float, str]] = {}  # kind -> (when, reason) of the last stop by a transport change
_PROCS: dict = {}  # spawned install child -> (leads its own process group, kind)
#: Row 1026 (Opus read): one lock per registered child, held by whoever checks it has ended and reaps it, and by a stop for the
#: whole check-then-signal of its group: the leader is never reaped between a check and a group signal, so the group id
#: signalled is never one the system has handed to another process.
_REAP_LOCKS: dict = {}
_TERMINATING: set = set()  # children a stop thread is ending now: a second stop does not start another
_ACTIVE_PULLS = 0  # daemon pulls streaming now, through the queue or the direct route
_TERMINATE_WAIT_S = 10.0


def note_for(reason: str | None, *, installer: bool = False) -> str:
    """The fixed note for a stop by ``reason`` (``"protected"`` or ``"unreadable"``, :mod:`src.safety.transport_watch`; or
    ``"offline"``, :func:`install_watch`)."""
    if reason == "offline":
        return AI_INSTALLER_OFFLINE_NOTE if installer else AI_INSTALL_OFFLINE_NOTE
    if reason == "unreadable":
        return AI_INSTALLER_UNREADABLE_NOTE if installer else AI_INSTALL_UNREADABLE_NOTE
    return AI_INSTALLER_STOPPED_NOTE if installer else AI_INSTALL_STOPPED_NOTE


def _offline_for_installs(since: tuple[bool, int] | None = None) -> bool:
    """True when an AI install may not send anything now: airplane mode is on and no AI-install window covers it.

    ``since`` (:func:`_window_mark`, taken when the install's watch was made): an install a window covered when it started is
    stopped when the window is CLOSED (going offline, the Stop button, "close now"), never because the window reached its
    deadline mid-download (final Opus read: that would look like a random failure, and the operator changed nothing)."""
    try:
        from src.ingest.egress_window import PURPOSE_AI_INSTALL, close_count, egress_permitted

        if egress_permitted(PURPOSE_AI_INSTALL):
            return False
        # covered at its start and the window only timed out: let it finish
        return not (since is not None and since[0] and close_count() == since[1])
    except Exception:  # noqa: BLE001 - an unreadable state stops the install rather than letting it run on
        return True


#: R1050 (4): what a NEW install step says when the window reached its deadline while an earlier download ran on.
PAST_DEADLINE_REFUSAL = (
    "The AI install window reached its deadline. The download that had already started was allowed to finish, but this "
    "new install step needs the network again: allow the AI install online to continue."
)


def past_deadline_or(message: str) -> str:
    """The refusal for a new install step: :data:`PAST_DEADLINE_REFUSAL` while an install runs on past the window's deadline."""
    try:
        from src.ingest.egress_window import past_deadline

        return PAST_DEADLINE_REFUSAL if past_deadline() else message
    except Exception:  # noqa: BLE001 - the plain refusal
        return message


def _window_mark() -> tuple[bool, int] | None:
    """Whether an AI-install window covers an install starting now (airplane mode on, window open), with the close count."""
    try:
        from src.ingest import kill_switch_active
        from src.ingest.egress_window import PURPOSE_AI_INSTALL, close_count, window_open

        gen = close_count()
        return (kill_switch_active() and window_open(PURPOSE_AI_INSTALL), gen)
    except Exception:  # noqa: BLE001 - unknown: no mark, so the plain rule applies
        return None


class _InstallWatch(TransportWatch):
    """:class:`TransportWatch` that also stops on going offline (row 1026), and keeps the window mark it started under (R1050)."""

    def __init__(self, mark: tuple[bool, int] | None) -> None:
        super().__init__()
        self._mark = mark

    def stop_reason(self) -> str | None:
        if _offline_for_installs(self._mark):
            with self._lock:
                if self._reason is None:
                    self._reason = "offline"
                return self._reason
        return super().stop_reason()


def install_watch():
    """Row 1026 (R1023): the watch an AI-install step checks at its boundaries. It stops on a transport change, exactly as
    every long download does, AND on going offline: airplane mode or the Stop button engaged with no AI-install window open,
    or that window closed (``"offline"``). The child it watches is a separate process the app's socket guard does not
    reach, so without this it went on downloading after the app said it was offline."""
    return _InstallWatch(_window_mark())


def record_stop(kind: str, reason: str) -> None:
    """Remember that the run of ``kind`` going now was stopped by a transport change, so its status can say why."""
    import time

    with _STOP_LOCK:
        _STOPPED_AT[kind] = (time.time(), reason)


def stop_note(kind: str, started_at: float | None) -> str | None:
    """The stop note when the run of ``kind`` that started at ``started_at`` was stopped by a transport change, else None."""
    with _STOP_LOCK:
        hit = _STOPPED_AT.get(kind)
    if hit is None or started_at is None or started_at > hit[0]:  # a run with no start time cannot be placed before the stop
        return None
    return note_for(hit[1], installer=kind == "ollama-installer")


def register_child(proc, *, group: bool = False, kind: str = "ollama-installer") -> None:
    """A spawned install child the switch must be able to stop (the Ollama script runs outside any job). ``group``: the child leads
    its own process group, and the stop signals the whole group. ``kind`` (row 1026): the step it belongs to, so a stop records
    the right one (a vLLM step's child is stopped through its job, which records its own)."""
    global _AT_EXIT
    with _STOP_LOCK:
        _PROCS[proc] = (group, kind)
        _REAP_LOCKS.setdefault(proc, _threading.Lock())
        if not _AT_EXIT:
            import atexit

            atexit.register(_stop_children_at_exit)
            _AT_EXIT = True


_AT_EXIT = False


def _stop_children_at_exit() -> None:
    """Row 1026 (final Opus read): a child that leads its own process group no longer gets the terminal's Ctrl-C or hang-up, so
    the app ends every install child it still holds when it exits, rather than leaving a download running with no switch over
    it. Never raises."""
    with _STOP_LOCK:
        procs = [(p, g) for p, (g, _k) in _PROCS.items()]
    import contextlib

    for proc, group in procs:
        with contextlib.suppress(Exception):  # exiting: end what can be ended
            _terminate(proc, group=group)


def pulls_streaming() -> bool:
    """Whether a daemon pull is streaming now (the queue's or the direct route's)."""
    with _STOP_LOCK:
        return _ACTIVE_PULLS > 0


def unregister_child(proc) -> None:
    with _STOP_LOCK:
        _PROCS.pop(proc, None)
        _REAP_LOCKS.pop(proc, None)


def _reap_lock(proc):
    """The child's reap lock (:data:`_REAP_LOCKS`); a fresh one for a child never registered (nobody else reaps it)."""
    with _STOP_LOCK:
        lock = _REAP_LOCKS.get(proc)
    return lock if lock is not None else _threading.Lock()


def peek_exit(proc) -> int | None:
    """The exit code of ``proc`` if it has ended, WITHOUT reaping it (as ``Popen.returncode``: negative for a signal); None while
    it runs. Where the system cannot look without reaping, ``poll`` under the child's reap lock."""
    import os

    with _reap_lock(proc):
        if proc.returncode is not None:
            return proc.returncode
        waitid = getattr(os, "waitid", None)
        if waitid is None:
            return proc.poll()
        try:
            res = waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return proc.poll()
        if res is None:
            return None
        return res.si_status if res.si_code == getattr(os, "CLD_EXITED", 1) else -res.si_status


def wait_child(proc) -> int:
    """Wait for ``proc`` to end and reap it, taking its reap lock only for the reap itself (never while it runs), so a stop that
    is signalling its group finishes first. Every owner of a registered child reaps it through this."""
    import time

    if not isinstance(getattr(proc, "pid", None), int):
        return proc.wait()  # not an OS process (a stand-in): there is no group id to protect
    while True:
        with _reap_lock(proc):
            if proc.returncode is not None:
                return proc.returncode
            if _ended_unreaped(proc):
                return proc.wait()
        time.sleep(0.1)


def pull_started() -> None:
    """A daemon pull began streaming (``OllamaClient.pull``), so a stop can name it even when it did not come from the queue."""
    global _ACTIVE_PULLS
    with _STOP_LOCK:
        _ACTIVE_PULLS += 1


def pull_ended() -> None:
    global _ACTIVE_PULLS
    with _STOP_LOCK:
        _ACTIVE_PULLS = max(0, _ACTIVE_PULLS - 1)


def _signal(proc, sig, group: bool) -> None:
    import os

    if group and os.name == "nt":
        # Row 1026: Windows has no process groups to signal; taskkill /T ends the child and every process it started.
        import subprocess

        from src.llm.model_store import child_env

        try:
            # The system's own copy by full path: a bare name is looked up in the app's and the current folder first.
            taskkill = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
            done = subprocess.run(  # noqa: S603 - fixed argv, the system's own tool
                [taskkill, "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10, check=False, env=child_env()
            )
            if done.returncode == 0 or proc.poll() is not None:
                return
            # security read A: taskkill refused (access denied, ...): end the child itself below rather than leave it running
        except (OSError, subprocess.SubprocessError):
            pass  # the child itself below
    if group and hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, sig)
            return
        except OSError:
            pass  # the group is gone or not ours: the child itself below
    proc.send_signal(sig)


def _ended_unreaped(proc) -> bool:
    """Whether ``proc`` has exited, WITHOUT reaping it (POSIX ``waitid`` with ``WNOWAIT``): while it is unreaped its pid, and so
    its process group id, cannot be handed to another process, so signalling the group stays safe. Elsewhere: ``poll``."""
    import os

    if proc.returncode is not None:
        return True
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return proc.poll() is not None
    try:
        res = waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return proc.poll() is not None
    return res is not None


def _terminate(proc, *, group: bool = False) -> None:
    """SIGTERM, a bounded wait, then SIGKILL; to the whole process group when ``group``. Never raises.

    Row 1026: for a group the leader is NOT reaped until the group's last SIGKILL is sent, so the group id cannot have been
    given to an unrelated process in between; a child someone else already reaped is not signalled as a group at all. The whole
    of it runs under the child's reap lock, which every owner's reap (:func:`wait_child`) takes too."""
    lock = _reap_lock(proc)
    with lock:
        _terminate_held(proc, group=group)


def _terminate_held(proc, *, group: bool) -> None:
    """:func:`_terminate` with the child's reap lock held."""
    import contextlib
    import signal
    import subprocess
    import time

    try:
        if group:
            if proc.returncode is not None:
                return  # already reaped: its group id may belong to another process by now
            _signal(proc, signal.SIGTERM, group)
            deadline = time.monotonic() + _TERMINATE_WAIT_S
            while not _ended_unreaped(proc) and time.monotonic() < deadline:
                time.sleep(0.05)
            if proc.returncode is None:  # still unreaped: the group id is still ours
                _signal(proc, getattr(signal, "SIGKILL", signal.SIGTERM), group)
            proc.wait(timeout=5)
            return
        if proc.poll() is not None:
            return
        _signal(proc, signal.SIGTERM, group)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_TERMINATE_WAIT_S)
        if proc.poll() is None:
            _signal(proc, getattr(signal, "SIGKILL", signal.SIGTERM), group)
            proc.wait(timeout=5)
    except Exception:  # noqa: BLE001, S110 - best effort: the child may already be gone
        pass


# An Ollama install the switch cut short may have unpacked part of the program. Until a run finishes, the binary it may have left
# is not reported as installed. The marker's time is compared with the binary's ctime (which unpacking sets and nothing can set
# back): a binary written after the marker came from a later install, by this app or by hand, and is believed.


def _interrupted_marker():
    from src.paths import data_dir

    return data_dir() / "ollama_install_interrupted"


def mark_ollama_install_interrupted(reason: str | None = None) -> None:
    try:
        from src.safety.file_lock import atomic_replace

        marker = _interrupted_marker()
        marker.parent.mkdir(parents=True, exist_ok=True)
        why = {"offline": "airplane mode was switched on", "failed": "the installer failed while it downloaded or unpacked"}.get(
            reason or "", "protected mode was switched on"
        )
        atomic_replace(marker, f"stopped because {why}\n")
    except OSError:
        pass  # the stop is said in the install's own note either way


def clear_ollama_install_interrupted() -> None:
    import contextlib

    with contextlib.suppress(OSError):
        _interrupted_marker().unlink(missing_ok=True)


def ollama_install_interrupted(binary: str | None) -> bool:
    """True while the binary at ``binary`` may be one a stopped install left half unpacked."""
    import os

    try:
        marked = _interrupted_marker().stat().st_mtime
    except OSError:
        return False
    if binary is None:
        return True
    try:
        return os.stat(binary).st_ctime <= marked
    except OSError:
        return True


def stop_running_installs(reason: str = "protected") -> list[str]:
    """Stop every AI-install step that is running, without waiting for any of them. Returns what was asked to stop (kinds only).

    Called after protected mode is saved (``"protected"``), and when the app goes offline (``"offline"``, row 1026: the kill
    switch, which airplane mode, the Stop button and a panic all engage). Never raises: the switch must not fail because of an
    install. :func:`wait_installs_stopped` waits for them."""
    import time

    from src.safety.transport_watch import bump

    stopped: list[str] = []
    now = time.time()
    if not _anything_to_stop():
        return stopped  # boot, unlock, a panic with no install going: no watch to wake, no pull manager to build
    bump()  # every running step's watch re-reads the mode at its next boundary
    with _STOP_LOCK:
        procs = [(p, g, k) for p, (g, k) in _PROCS.items()]
    try:
        from src.jobs.background import get_job

        for kind in ("vllm-install", "vllm-model-download"):
            job = get_job(kind)
            if job is not None and job.status().get("running"):
                if not job.stop_requested():  # a run the operator already cancelled keeps reading as theirs
                    with _STOP_LOCK:
                        _STOPPED_AT[kind] = (now, reason)
                job.cancel()  # its runner terminates the child (SIGTERM, bounded wait, SIGKILL) at its next poll
                stopped.append(kind)
    except Exception:  # noqa: BLE001, S110 - one source of installs never hides the others
        pass
    try:
        from src.llm.pull_queue import get_pull_manager

        queued = get_pull_manager().stop_all(note_for(reason))
    except Exception:  # noqa: BLE001, S110
        queued = False
    with _STOP_LOCK:
        streaming = _ACTIVE_PULLS > 0
    if queued or streaming:  # a pull on the direct route is stopped by the generation above and named here
        stopped.append("ollama-pull")
    if procs:
        for kind in sorted({k for _, _, k in procs}):
            if kind == "ollama-installer":  # a vLLM step's child is stopped and recorded through its job above
                with _STOP_LOCK:
                    _STOPPED_AT[kind] = (now, reason)
                stopped.append(kind)
        for proc, group, _kind in procs:
            with _STOP_LOCK:
                if proc in _TERMINATING:
                    continue  # a stop is already ending it
                _TERMINATING.add(proc)
            _threading.Thread(
                target=_terminate_once, args=(proc, group), name="ai-install-stop", daemon=True
            ).start()
    return stopped


def _terminate_once(proc, group: bool) -> None:
    try:
        _terminate(proc, group=group)
    finally:
        with _STOP_LOCK:
            _TERMINATING.discard(proc)


def _anything_to_stop() -> bool:
    """Whether any AI-install step may be going: a registered child, a streaming pull, a queued pull, or a vLLM job running."""
    with _STOP_LOCK:
        if _PROCS or _ACTIVE_PULLS > 0:
            return True
    try:
        from src.jobs.background import get_job

        for kind in ("vllm-install", "vllm-model-download"):
            job = get_job(kind)
            if job is not None and job.status().get("running"):
                return True
    except Exception:  # noqa: BLE001 - an unreadable job table is treated as one that may hold an install
        return True
    try:
        import sys

        pq = sys.modules.get("src.llm.pull_queue")  # never imported here just to ask: no import, no queue, nothing queued
        if pq is not None:  # once the queue module is loaded, its manager is cheap to ask (no network, no thread)
            st = pq.get_pull_manager().status()
            if st.get("active") is not None or st.get("queue"):
                return True
    except Exception:  # noqa: BLE001
        return True
    return False


def installs_running() -> list[str]:
    """The AI-install steps whose download may still be going: a spawned child still alive, a vLLM install or model download
    job still running, a daemon pull still streaming. Kinds only. Conservative by design: a vLLM job counts until its worker
    returns, local clean-up after the stop included, so the answer may say "may still be downloading" a little longer than
    the download itself lasts, never shorter."""
    out: list[str] = []
    with _STOP_LOCK:
        procs = [(p, k) for p, (_g, k) in _PROCS.items()]
        streaming = _ACTIVE_PULLS > 0
    for kind in sorted({k for p, k in procs if not _ended_unreaped(p)}):
        out.append(kind)
    try:
        from src.jobs.background import get_job

        for kind in ("vllm-install", "vllm-model-download"):
            job = get_job(kind)
            if job is not None and job.status().get("running"):
                out.append(kind)
    except Exception:  # noqa: BLE001, S110 - one source never hides the others
        pass
    if streaming:
        out.append("ollama-pull")
    return out


def wait_installs_stopped(timeout: float = 20.0) -> list[str]:
    """Row 1026: wait, within ``timeout`` seconds, for every AI-install step to end. Returns those still going (empty: all
    ended), so the answer that says "offline" is never sent while a child the app started is still downloading unless it
    says so."""
    import time

    deadline = time.monotonic() + timeout
    while True:
        left = installs_running()
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(0.2)


#: Row 1026: what an answer that says "offline" adds when an AI install it asked to stop is still going after the wait. The page
#: shows this sentence (x12).
AI_INSTALL_STILL_RUNNING = (
    "Offline for this app, but the AI install it started has not stopped yet: it may still be downloading. Check the task manager."
)


def offline_answer_wait() -> bool:
    """Row 1026: wait (bounded) for every AI install to end after the app went offline. True when one is still going, which
    the answer must then say. Never raises."""
    try:
        return bool(wait_installs_stopped())
    except Exception:  # noqa: BLE001 - unknown reads as still going: the answer never claims more than it knows
        return True
