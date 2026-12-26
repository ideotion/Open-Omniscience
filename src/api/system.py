"""System vitals: honest, live readout of what the app is doing to the machine.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Loopback-only, single-user: this is the app observing *itself*, never telemetry --
nothing is sent anywhere. Every figure is real and honestly attributed:

  * cpu_percent / rss_bytes / disk I/O  -> this process, via psutil.
  * scraping throughput (fetch_bytes_total) -> measured at our own ethical fetcher,
    so it is correctly attributed to THIS app. psutil's network counters are
    system-wide (it cannot attribute bytes to a process), so any net figure we
    expose from psutil is explicitly labelled ``system_wide`` -- never passed off
    as the app's own traffic.

Rates are not computed here: the endpoint returns cumulative counters + a clock,
and the caller derives bytes/s by diffing two snapshots. That keeps every number a
real measurement rather than a fabricated instantaneous value. Fields that the
platform cannot supply are returned as ``null`` (honest "unknown", never a guess).
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from src.api import control_lane
from src.api.cross_site import refuse_cross_site_get
from src.monitoring.activity import activity_monitor
from src.monitoring.secret_scrub import http_detail, log_failure

router = APIRouter(prefix="/api/system", tags=["system"])
_LOG = logging.getLogger(__name__)


class ShutdownBody(BaseModel):
    confirm: bool = False


class EgressWindowBody(BaseModel):
    """Open or close the AI-install egress window."""

    open: bool = False
    ttl_s: float | None = None


@router.post("/shutdown")
async def system_shutdown_route(body: ShutdownBody) -> dict:
    """The power button. On its own thread, so it never waits behind slow reads (row 1337, :mod:`src.api.control_lane`)."""
    return await control_lane.power_off(lambda: system_shutdown(body))


def system_shutdown(body: ShutdownBody) -> dict:
    """Stop the app from the GUI (a power button + confirm) — the equivalent of Ctrl-C.

    NOT uninstall, NOT panic: the data directory, corpus and keys are untouched; the
    server process simply exits. ``confirm`` must be true.
    """
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirmation required to shut down")
    from src.safety.shutdown import request_shutdown

    if control_lane.wiping():
        # Row 1358: the stop comes when the wipe has ended, so the wipe is never cut and the page that asked for it gets its answer
        threading.Thread(target=_stop_after_the_wipe, name="oo-stop-after-wipe", daemon=True).start()
        return {"ok": True, "wiping": True, "detail": "The emergency wipe is still erasing. The app closes when it has finished."}
    return request_shutdown(confirm=True)


def _stop_after_the_wipe() -> None:
    from src.safety.shutdown import request_shutdown

    while control_lane.wiping():
        time.sleep(0.2)
    request_shutdown(confirm=True)


# Process handle + start time, resolved once. psutil is a core dependency, but we
# stay defensive: if it is somehow unavailable the endpoint still returns the
# fetcher-measured activity (which needs no psutil).
try:
    import psutil

    _PROC = psutil.Process(os.getpid())
    # Prime cpu_percent so the first real call reports a meaningful delta, not 0.0.
    _PROC.cpu_percent(interval=None)
    _HAVE_PSUTIL = True
except Exception:  # noqa: BLE001 - any failure -> degrade honestly, never fabricate
    psutil = None  # type: ignore[assignment]
    _PROC = None
    _HAVE_PSUTIL = False

_BOOT_TS = time.time()


class UpdateApplyBody(BaseModel):
    """Install the version a check just read. ``ref``/``sha`` must equal that check's answer; ``confirm`` must be true."""

    confirm: bool = False
    ref: str = ""
    sha: str = ""


@router.post("/update/check")
def update_check() -> dict:
    """Ask GitHub for the newest published version (the ONE in-process fetch of the update path; guarded session, kill-switch gated)."""
    from src.maintenance.self_update import UpdateError, check
    from src.safety.fetcher import NetworkBlocked, TransportUnavailable
    from src.safety.transport_watch import TransportStopped, stop_text_of

    try:
        return check()
    except NetworkBlocked:
        raise HTTPException(
            status_code=409, detail={"code": "airplane", "message": "Airplane mode is on: the update check did not run. Go online first."}
        ) from None
    except TransportUnavailable:
        # never named as airplane mode (#14e's corollary): it is the proxy protected mode needs, not the operator's switch.
        # Row 250 (R766): when the settings could not be read, nobody chose protected mode, so the refusal says what is true.
        from src.maintenance.self_update import (
            BLOCKED_SETTINGS_UNREADABLE,
            SETTINGS_UNREADABLE_CHECK_REFUSAL,
            protected_reason,
        )

        if protected_reason() == BLOCKED_SETTINGS_UNREADABLE:
            raise HTTPException(
                status_code=409, detail={"code": "settings_unreadable", "message": SETTINGS_UNREADABLE_CHECK_REFUSAL}
            ) from None
        raise HTTPException(
            status_code=409, detail={"code": "protected_no_proxy", "message": "Protected mode has no usable proxy: the update check did not run."}
        ) from None
    except TransportStopped as exc:
        # R768/R769: protected mode was switched on, or the settings stopped reading, while the check ran: the fixed note, never a 500
        raise HTTPException(status_code=409, detail={"code": "transport_stopped", "message": stop_text_of(exc)}) from None
    except UpdateError as exc:
        raise HTTPException(status_code=502, detail=http_detail(exc)) from None


@router.get("/update/status")
def update_status() -> dict:
    """Local reads only: this install's updatability and what the helper recorded about the last attempt."""
    from src.maintenance.self_update import (
        current_version,
        install_status,
        last_result,
        protected_reason,
    )

    st = install_status()
    return {
        "current": current_version(),
        # read first by the button, so protected mode is named before the consent popup would switch airplane mode off for nothing
        # R766: "protected" or "settings_unreadable", so the button names the real reason
        "blocked": protected_reason(),
        "install": {k: st[k] for k in ("kind", "can_apply", "reason", "manual_steps")},
        "last_result": last_result(),
    }


@router.post("/update/apply")
def update_apply(body: UpdateApplyBody) -> dict:
    """Stop the app cleanly and let the helper apply the checked version, then start the app again. Needs ``confirm`` and the exact checked ref/sha."""
    if not body.confirm:
        raise HTTPException(status_code=400, detail="confirmation required to update")
    from src.maintenance.self_update import (
        AIRPLANE_REFUSAL,
        PROTECTED_REFUSAL,
        SETTINGS_UNREADABLE_REFUSAL,
        AirplaneRefused,
        ProtectedRefused,
        SettingsUnreadableRefused,
        UpdateError,
        begin_apply,
    )

    try:
        # Refused first, before anything stops, while airplane mode is on or protected mode is chosen: the helper's git and pip run in a
        # separate process the socket guard and the proxy do not reach. Then the helper waits for this process to exit before touching anything.
        begin_apply(body.ref, body.sha)
    except AirplaneRefused:
        raise HTTPException(status_code=409, detail={"code": "airplane", "message": AIRPLANE_REFUSAL}) from None
    except SettingsUnreadableRefused:
        raise HTTPException(
            status_code=409, detail={"code": "settings_unreadable", "message": SETTINGS_UNREADABLE_REFUSAL}
        ) from None
    except ProtectedRefused:
        raise HTTPException(status_code=409, detail={"code": "protected", "message": PROTECTED_REFUSAL}) from None
    except UpdateError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from None
    # Pause everything: the kill switch refuses every new request, then the ordinary shutdown closes the database and the WAL.
    from src.ingest import activate_kill_switch

    activate_kill_switch()
    from src.safety.shutdown import request_shutdown

    out = request_shutdown(confirm=True)
    out["detail"] = "The app is stopping to update; it starts again by itself. Reload this page in a minute."
    return out


def _process_vitals() -> dict:
    """Per-process CPU / memory / disk I/O via psutil, or nulls if unavailable."""
    out: dict = {
        "available": _HAVE_PSUTIL,
        "cpu_percent": None,
        "rss_bytes": None,
        "vms_bytes": None,
        "num_threads": None,
        "io_read_bytes": None,
        "io_write_bytes": None,
    }
    if not _HAVE_PSUTIL or _PROC is None:
        return out
    try:
        with _PROC.oneshot():
            # psutil reports PER-CORE process percentages (160% = 1.6 cores),
            # which read as "more than the whole OS" (live-test bug 2026-06-11).
            # Normalize to a share of TOTAL machine capacity, like OS monitors.
            ncpu = psutil.cpu_count() or 1
            out["cpu_percent"] = round(_PROC.cpu_percent(interval=None) / ncpu, 1)
            out["cpu_cores"] = ncpu
            mem = _PROC.memory_info()
            out["rss_bytes"] = int(getattr(mem, "rss", 0))
            out["vms_bytes"] = int(getattr(mem, "vms", 0))
            out["num_threads"] = int(_PROC.num_threads())
    except Exception:  # noqa: BLE001 - never let observation break the app
        pass
    # io_counters is unavailable on some platforms (e.g. macOS) -> honest null.
    try:
        io = _PROC.io_counters()
        out["io_read_bytes"] = int(io.read_bytes)
        out["io_write_bytes"] = int(io.write_bytes)
    except Exception:  # noqa: BLE001
        pass
    return out


def _system_net() -> dict | None:
    """System-wide network counters (NOT this process). Clearly labelled as such."""
    if not _HAVE_PSUTIL:
        return None
    try:
        n = psutil.net_io_counters()
        return {"bytes_sent": int(n.bytes_sent), "bytes_recv": int(n.bytes_recv)}
    except Exception:  # noqa: BLE001
        return None


@router.get("/vitals")
def system_vitals() -> dict:
    """A point-in-time snapshot of the app's own resource use + live scraping.

    Cumulative counters (bytes, io) + ``at`` (epoch seconds) let the UI compute
    rates by diffing successive snapshots. ``scraping.current_fetch`` is the URL
    being fetched *right now* (or null when idle).
    """
    out = {
        "at": time.time(),
        "uptime_s": round(time.time() - _BOOT_TS, 1),
        "process": _process_vitals(),
        "scraping": activity_monitor.snapshot(),
        # System-wide (not this process) -- labelled so the UI never misattributes it.
        "network_system_wide": _system_net(),
    }
    # The chronology's three numbers (2026-09-18): restarts since the ledger began,
    # time since the last restart, the previous session's end. A cached file read,
    # never a fabricated count -- absent when the ledger has nothing.
    try:
        from src.monitoring.chronology import for_vitals

        out["session"] = for_vitals()
    except Exception as exc:  # noqa: BLE001 - the vitals never fail on a ledger read
        log_failure(_LOG, "vitals: chronology summary unavailable", exc, level=logging.DEBUG)
    return out


@router.get("/network")
async def network_mode() -> dict:
    """The app-wide network mode (the kill switch, surfaced as online/offline)."""
    from src.ingest import kill_switch_active, online_since

    return {"online": not kill_switch_active(), "online_since": online_since()}


@router.get("/interfaces")
def local_interfaces() -> dict:
    """The machine's LOCAL network addresses, for the online-consent popup.

    Read from the kernel's interface tables via psutil — NEVER a network call
    (fetching a public-IP echo before consent would itself be network traffic
    while "offline"). Loopback and link-local addresses are skipped: the list
    answers "what addresses does this machine present to its networks". The
    public address beyond them is whatever the ISP/VPN presents; this app does
    not check it, and the UI says so.
    """
    interfaces: list[dict] = []
    if _HAVE_PSUTIL:
        try:
            import socket as _socket

            for name, addrs in psutil.net_if_addrs().items():
                ips = []
                for a in addrs:
                    if a.family not in (_socket.AF_INET, getattr(_socket, "AF_INET6", None)):
                        continue
                    ip = (a.address or "").split("%")[0]
                    if not ip or ip.startswith(("127.", "169.254.", "fe80")) or ip == "::1":
                        continue
                    ips.append(ip)
                if ips:
                    interfaces.append({"interface": name, "addresses": ips})
        except Exception:  # noqa: BLE001 - degrade honestly below, never fabricate
            pass
    return {
        "available": _HAVE_PSUTIL,
        "interfaces": interfaces,
        "method": (
            "psutil.net_if_addrs() — the kernel's own interface tables, read "
            "locally; no packet leaves the machine. Loopback and link-local "
            "addresses omitted."
        ),
    }


@router.post("/network")
async def set_network_mode_route(payload: dict, request: Request) -> dict:
    """Flip the network mode without ever waiting behind another request (row 1337): going offline, the switch is set here, before this function waits for anything.
    What it ends is ended at once, on a thread; the collector's start and stop run one after the other, in the order they were asked for."""
    if payload.get("online"):
        from src.ingest import kill_switch_active

        async with control_lane.while_asked(request):
            return await control_lane.in_turn(lambda: set_network_mode(payload), lambda: {"online": not kill_switch_active()})
    return await go_offline_route()


@router.post("/network/offline")
async def go_offline_route() -> dict:
    """Airplane mode, asked for without a body (row 1491): the web server gives up a request that has one when its page closes before it was read, and the press was
    lost. This one counts once its first bytes have arrived, as Stop's does. The app's pages send this one."""
    from src.ingest import end_what_the_switch_stops, engage_kill_switch

    engage_kill_switch()
    ended = control_lane.at_once(end_what_the_switch_stops)
    done = control_lane.in_order(lambda: set_network_mode({"online": False}, engaged=True))
    await ended
    return await control_lane.say_if_an_install_goes_on(await control_lane.within(done, {"online": False}))


def set_network_mode(payload: dict, *, engaged: bool = False) -> dict:
    """Flip the app-wide network mode (maintainer-ruled 2026-06-11: a first-
    class top-bar play/pause, not a control buried in a sub-tab).

    Offline = the global kill switch: every NEW fetch on every path is refused
    immediately; one already-in-flight HTTP request may still complete (an
    open socket cannot be honestly un-sent) — the UI says so.

    ``engaged``: the route has set the switch already. Setting it again here, later, would undo a press to go online made in between. The route also waits for a
    stopping AI install itself, so that this wait does not hold the next press.

    Offline always wins over an EARLIER press to go online that was still waiting for its turn (row 1337): such a press opens nothing and
    starts nothing, and its answer says ``online: false``.
    """
    from src.ingest import (
        activate_kill_switch,
        arrival_epoch,
        clear_kill_switch_unless_engaged_since,
        kill_switch_active,
        note_operator_crossed_online,
    )

    online = bool(payload.get("online"))
    if online:
        if not clear_kill_switch_unless_engaged_since(arrival_epoch()):
            _LOG.warning("a request to go online was dropped: the app was sent offline after it")
            return {"online": not kill_switch_active()}
        # THE decision, recorded here rather than inside the clearing: a slow
        # background boot upkeep must not re-engage airplane over it (field report
        # 2026-08-02, "sometimes the app remains in airplane mode with no explanation").
        note_operator_crossed_online()
    elif not engaged:
        activate_kill_switch()
    return _follow_network_mode(online, engaged=engaged)


def go_online_unless_stopped_since(epoch: int) -> dict | None:
    """Go online for a decision made EARLIER (``epoch`` = :func:`src.ingest.kill_switch_epoch` read at the press), as
    :func:`set_network_mode` does; ``None``, with nothing opened or started, when airplane mode was engaged at any time since.

    For a job that opens the network long after the person agreed to it (the release run, hours of backup and restores later): the
    person's later word wins. It then does what the toggle does, and clears the switch only this once."""
    from src.ingest import clear_kill_switch_unless_engaged_since, note_operator_crossed_online

    if not clear_kill_switch_unless_engaged_since(epoch):
        return None
    note_operator_crossed_online()
    return _follow_network_mode(True)


def stand_down(reason: str) -> None:
    """Undo an unattended arming the person stopped by going offline: its log is disarmed with ``reason`` and its qualification
    drain, the collector and the Wikipedia lane are stopped. The switch is theirs and is not touched: when they are online again, or
    come back while this stops things, what going online starts is started (their own start may have found the old loop still ending)."""
    from src.ingest import kill_switch_active
    from src.monitoring import expedition

    if kill_switch_active():
        _follow_network_mode(False)
        with contextlib.suppress(Exception):  # the drain is a job of its own; a refused cancel leaves it behind the engaged switch
            from src.api.source_management import _BULK_QUALIFICATION_JOB

            _BULK_QUALIFICATION_JOB.cancel()
        if not kill_switch_active():
            _follow_network_mode(True)
    try:
        expedition.disarm(reason)
    except Exception as exc:  # noqa: BLE001 - the log must never decide what the network does
        log_failure(_LOG, "unattended log: could not be disarmed", exc, level=logging.WARNING)


def _follow_network_mode(online: bool, *, engaged: bool = False) -> dict:
    """What follows the switch once it is set: the collector and the Wikipedia lane start or stop, and the crossing is recorded.
    ``engaged``: see :func:`set_network_mode`."""
    from src.ingest import kill_switch_active

    # Online ⟺ collecting (maintainer 2026-06-18): crossing online immediately
    # starts the continuous background collector (articles + markets/indices +
    # calendars + watched Wikipedia + …); crossing offline (airplane) stops it —
    # "the only reason to stop it is airplane mode". So EVERY path to online (the
    # top-bar airplane button, the first-launch wizard's "Go online", any consented
    # action) begins collection at once, with no separate Collect/Start step. The
    # kill switch is set FIRST so a stop winds the in-flight pass down fast. Gated
    # by OO_NO_SCHEDULER (tests/headless drive the scheduler themselves).
    if os.getenv("OO_NO_SCHEDULER", "0") != "1":
        try:
            from src.scheduler.runner import get_scheduler

            scheduler = get_scheduler()
            if online:
                # Going online IS the operator starting collection (R117): it tries a database-damage
                # latch again exactly as POST /api/scheduler/start does (database/damage.py); the first
                # failed read puts the pause back. The Wikipedia lane's own start releases that file's.
                from src.database import damage

                damage.retry_for_collection_start("the network toggle went online")
                scheduler.start()  # idempotent: no-op if already running
            else:
                scheduler.stop()  # idempotent: no-op if not running
        except Exception as exc:  # noqa: BLE001 - a scheduler hiccup must never fail the toggle
            log_failure(_LOG, f"network toggle: scheduler {'start' if online else 'stop'} failed", exc, level=logging.WARNING)
        # THE WIKIPEDIA LANE RIDES THE SAME SEAM (S04-09, Q702's NOTE). Its default is
        # ON, which is a statement about what happens when the operator goes online --
        # never a reason to go online for them. So it starts HERE, behind the same one
        # consent popup as every other collection, and stops the moment airplane mode
        # is engaged. It is deliberately NOT started by the boot path: the app boots
        # into airplane mode and makes zero calls.
        #
        # Its own functions never raise, and this call is still wrapped, because the
        # rule one block up is the rule: a lane hiccup must never fail the toggle.
        try:
            from src.wiki.service import start_wiki_lane, stop_wiki_lane

            if online:
                start_wiki_lane()
            else:
                stop_wiki_lane()
        except Exception as exc:  # noqa: BLE001 - see above
            log_failure(_LOG, f"network toggle: wiki lane {'start' if online else 'stop'} failed", exc, level=logging.WARNING)
    # The chronology (2026-09-18): every online/offline crossing is a timeline event,
    # recorded by the seam that does it. Best-effort; the ledger never fails a toggle.
    try:
        from src.monitoring.session_history import record_event

        record_event("network", online=not kill_switch_active())
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "session ledger: network event failed", exc, level=logging.DEBUG)
    out = {"online": not kill_switch_active()}
    if not online and not engaged:
        # Row 1026 (R1023): the kill switch above asked every AI install to stop; the answer that says "offline" waits, within a
        # bound, until no child the app started is still downloading, and says so when one is.
        from src.llm.install_transport import offline_answer_wait

        if offline_answer_wait():
            out["ai_install_still_running"] = True
    return out


# --------------------------------------------------------------------------- #
# The AI-install egress window: go online for the local-AI install WITHOUT
# starting the collector.
#
# Operator, 2026-08-01: "divulging your IP to ollama and vllm is not the same as
# divulging it to all scrapped sources". POST /api/system/network cannot express
# that -- it clears the kill switch AND starts the collector in one ruled step
# ("Online <=> collecting"). These two routes are a THIRD state instead: the kill
# switch stays ENGAGED, so every other gated fetch keeps refusing itself, and only
# the handful of AI-install gates are exempted.
#
# Deliberately NOT reusing /network: that endpoint stays byte-identical, so the
# maintainer ruling it encodes is untouched and its consent popup, its invariant
# and its tests cannot be regressed by this feature.
# --------------------------------------------------------------------------- #
@router.get("/egress-window")
def egress_window_status() -> dict:
    """Live state of the AI-install egress window.

    Reaps first: this is the poll the UI runs while a window is open, so it is
    also where a window whose install has finished (or failed, or been cancelled)
    gets closed -- one rule covering all three outcomes, keyed on "nothing is
    running any more" rather than on a hook per outcome.
    """
    from src.ingest import egress_window as ew

    ew.reap_idle()
    return ew.status(with_collector=True) | {"ai_install_blocked": _ai_install_blocked()}


def _ai_install_blocked() -> str | None:
    """R763: ``"protected"`` when the AI install refuses protected mode, so the dialog refuses before it asks, as the update does;
    ``"settings_unreadable"`` when the settings could not be read (R766: refused the same, said differently)."""
    from src.llm.install_transport import ai_install_block_reason

    return ai_install_block_reason()


async def _opening_asker_is_here(body: EgressWindowBody, request: Request) -> AsyncIterator[None]:
    """``control_lane.refuse_if_gone`` for an opening only: a page that is closing the window need not wait for the answer."""
    if not body.open:
        yield
        return
    async with control_lane.while_asked(request):
        yield


@router.post("/egress-window", dependencies=[Depends(_opening_asker_is_here)])
def set_egress_window(body: EgressWindowBody) -> dict:
    """Open (the consented act) or close the AI-install egress window.

    NEVER touches the scheduler -- that is the whole point, and the reason this
    is not a variant of ``set_network_mode``. Opening starts, queues and schedules
    nothing; it only stops the AI-install gates from refusing.
    """
    from src.ingest import arrival_epoch, switch_engaged_after
    from src.ingest import egress_window as ew

    if body.open:
        try:
            opened = ew.open_window(ew.PURPOSE_AI_INSTALL, ttl_s=body.ttl_s)
        except ew.EgressWindowError as exc:
            raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
        if switch_engaged_after(arrival_epoch()):
            # Row 1337: the app was sent offline after this was asked for, and that wins. Looked at AFTER the opening, so a press in between is seen here or
            # closes the window itself. The answer is the closed window's own status, which is what the page reads.
            ew.close_window()
            opened = ew.status(with_collector=True)
        return opened | {"collector_running": ew.collector_running()}
    ew.close_window()
    # Row 1026 (R1023): closing the window while airplane mode is on ends what it allowed, as going offline does.
    from src.ingest import kill_switch_active

    out = ew.status(with_collector=True)
    if kill_switch_active():
        from src.llm.install_transport import offline_answer_wait, stop_running_installs

        out["ai_installs_stopped"] = bool(stop_running_installs("offline"))
        if offline_answer_wait():
            out["ai_install_still_running"] = True
    return out


# --------------------------------------------------------------------------- #
# THE UNATTENDED RUN — one button, armed before a multi-day absence.           #
#                                                                             #
# 2026-08-12 field ask: a dedicated slow machine is left running for ~10 days  #
# on a million-article corpus, and the operator wants ONE control to press     #
# before leaving. This composes surfaces that already exist rather than adding #
# a second way to collect: going online IS starting the collector (the ruled   #
# online-implies-collecting semantics above), and the qualification backlog    #
# already has a cancellable, memory-guard-aware background job. What is new    #
# here is (a) doing both from one press, (b) taking one measured safety        #
# decision first, and (c) arming the expedition log so the absence has a       #
# record the operator can copy back.                                          #
# --------------------------------------------------------------------------- #

def _went_offline_meanwhile() -> HTTPException:
    """The app was sent offline after the unattended run was asked for: nothing is armed and nothing collects (row 1337)."""
    from src.api.scheduler import _STOP_KEPT, _STOPPED_DURING_START, _refusal

    return _refusal(_STOPPED_DURING_START, True, _STOP_KEPT)


@router.post("/unattended/start", dependencies=[Depends(control_lane.refuse_if_gone)])
def unattended_start(payload: dict | None = None) -> dict:
    """Arm an unattended run: go online (which starts continuous collection, per the
    ruled online-implies-collecting semantics), optionally start the bulk qualification
    drain, and arm the expedition log.

    This is the ONE control to press before a multi-day absence. It is idempotent --
    pressing it twice keeps the original start time, because the window a returning
    operator cares about is the whole absence.

    ``qualify`` (default: decide from the measurement) forces the backlog drain on or
    off explicitly. The decision and its basis are always recorded in the log, so a run
    that declined to qualify says so rather than looking like one that simply found
    nothing to do."""
    from src.ingest import (
        arrival_epoch,
        clear_kill_switch_unless_engaged_since,
        note_operator_crossed_online,
    )

    # 1. Online. Same two calls the top-bar toggle makes, in the same order, so the
    #    consent semantics and the crossed-online record are identical -- this button
    #    is a composition of the ruled path, never a second way in.
    if not clear_kill_switch_unless_engaged_since(arrival_epoch()):
        raise _went_offline_meanwhile()
    note_operator_crossed_online()
    return arm_unattended(payload)


def arm_unattended(payload: dict | None = None, *, epoch: int | None = None) -> dict:
    """Everything the unattended start does after going online. It never touches the kill switch, so a job that calls it later than
    the person's press (the release run) cannot undo an airplane mode engaged in between. Such a job gives the ``epoch`` it read at
    the press: engaged since, no step still to come is started, and the answer says ``armed: false``."""
    payload = payload or {}
    force = payload.get("qualify")
    note = str(payload.get("note") or "")[:200]

    from src.database.session import session_scope
    from src.ingest import kill_switch_active, switch_engaged_after
    from src.monitoring import expedition

    def stopped() -> bool:
        return epoch is not None and (kill_switch_active() or switch_engaged_after(epoch))  # not a changed fetch mode (row 1349)

    not_armed = {"armed": False, "online": False, "reason": "airplane_mode_turned_on"}
    if stopped():
        return not_armed

    # 2. Collection. Idempotent; gated exactly like the network toggle.
    collecting = None
    if os.getenv("OO_NO_SCHEDULER", "0") != "1":
        try:
            from src.database import damage
            from src.scheduler.runner import get_scheduler

            damage.retry_for_collection_start("the unattended start")  # the operator trying again
            get_scheduler().start()
            if kill_switch_active():
                get_scheduler().stop()  # sent offline while this was starting: the Stop is kept (row 1337)
            else:
                collecting = get_scheduler().is_running()
        except Exception as exc:  # noqa: BLE001 - a scheduler hiccup must not lose the arming
            log_failure(_LOG, "unattended start: scheduler start failed", exc, level=logging.WARNING)
            collecting = False
    if kill_switch_active():
        raise _went_offline_meanwhile()

    # 3. The measured safety decision, then the backlog drain.
    with session_scope() as db:
        safety = expedition.qualification_safety(db)
    if force is not None:
        safety = {**safety, "safe": bool(force), "basis": "operator override",
                  "reason": f"operator set qualify={bool(force)} explicitly"}

    if stopped():  # that read can take minutes on a large library
        return not_armed
    qualification = {"started": False, "reason": safety["reason"]}
    if safety["safe"]:
        try:
            from src.api.source_management import _BULK_QUALIFICATION_JOB
            from src.config.power_profiles import qualification_batch_size

            job = _BULK_QUALIFICATION_JOB.start(batch_size=qualification_batch_size())
            qualification = {"started": True, "job": job}
        except RuntimeError:
            qualification = {"started": False, "reason": "already running"}
        except Exception as exc:  # noqa: BLE001 - never lose the arming over the drain
            log_failure(_LOG, "unattended start: bulk qualification failed to start", exc, level=logging.WARNING)
            qualification = {"started": False, "reason": f"could not start: {type(exc).__name__}"}

    state = expedition.arm(
        safety={**safety, "bulk_qualification_started": qualification["started"]},
        note=note,
    )
    expedition.record_event(
        "job-started",
        "collection online"
        + ("; bulk qualification started" if qualification["started"]
           else f"; bulk qualification not started ({qualification.get('reason')})"),
    )
    return {
        "armed": True,
        "online": not kill_switch_active(),
        "collecting": collecting,
        "qualification": qualification,
        "safety": safety,
        "started_at": state.get("started_at"),
    }


@router.post("/unattended/stop")
def unattended_stop(payload: dict | None = None) -> dict:
    """Disarm the run. Deliberately does NOT stop collection or cancel the drain: the
    operator may want the record closed while the machine keeps working, and stopping
    collection already has its own control (the airplane toggle). Nothing is destroyed
    -- the log stays readable."""
    from src.monitoring import expedition

    reason = str((payload or {}).get("reason") or "")[:200]
    expedition.disarm(reason)
    return {"armed": False}


@router.get("/unattended/log")
def unattended_log(fmt: str = "text") -> dict:
    """The expedition log. A PLAIN FILE READ plus in-memory state -- it never scans the
    corpus, so this is safe to press on a slow machine mid-run, with jobs still running.

    ``fmt=text`` (default) returns the copy-pasteable rendering; ``fmt=json`` returns
    the structured digest."""
    from src.monitoring import expedition

    d = expedition.digest()
    if fmt == "json":
        return d
    return {"text": expedition.render_text(d)}


# ROW 1029 (coordinator ruling 2026-12-16): the values the old-store repair cleared. A store stamped below the data floor gets
# the data steps it skipped at its next boot (src.database.migrate._floor_data_steps), and a rating of 5 or a country "us"
# it clears may have been the operator's own: the store cannot tell it from the default it once invented. Each cleared value
# was first written to the kept record; these three routes let the one-time notice show the counts, let the operator
# download the list (a sources CSV the catalog import reads back), and dismiss the notice. Dismissing keeps the record.
_FLOOR_CSV_COLUMNS = ("name", "domain", "rss_url", "country", "reliability_score", "cleared_field", "cleared_by", "cleared_at", "value_now")


def _floor_record() -> dict | None:
    from src.config.kv_store import kv_get_json
    from src.database.migrate import FLOOR_CLEARED_KEY

    rec = kv_get_json(FLOOR_CLEARED_KEY)
    return rec if isinstance(rec, dict) and isinstance(rec.get("items"), list) else None


@router.get("/floor-cleared")
def floor_cleared() -> dict:
    """Counts only: how many ratings of 5 and how many countries the repair cleared, when, and whether the notice was
    dismissed. ``{"present": false}`` on a store that never needed it."""
    rec = _floor_record()
    if rec is None:
        return {"present": False}
    items = [i for i in rec["items"] if isinstance(i, dict)]
    return {
        "present": True,
        "at": rec.get("at"),
        "dismissed": bool(rec.get("dismissed")),
        "reliability": sum(1 for i in items if i.get("field") == "reliability_score"),
        "country": sum(1 for i in items if i.get("field") == "country"),
    }


@router.get("/floor-cleared.csv", dependencies=[Depends(refuse_cross_site_get)])
def floor_cleared_csv():
    """The list, one row per cleared value, in the sources CSV's own columns: the cleared value sits in its column
    (``country`` or ``reliability_score``), so re-importing the rows the operator keeps sets those values again."""
    import csv
    import io

    from fastapi.responses import StreamingResponse

    from src.utils.security import csv_safe_cell

    rec = _floor_record()
    if rec is None:
        raise HTTPException(status_code=404, detail="no values were cleared on this store")
    # The source's domain, name and feed as they are NOW (a re-import sets every non-empty column, so the ones recorded at the clear
    # would undo a rename made since); the recorded ones only for a source no longer here.
    now_of: dict[int, tuple] = {}
    ids = sorted({int(i["source_id"]) for i in rec["items"] if isinstance(i, dict) and isinstance(i.get("source_id"), int)})
    if ids:
        from src.database.models import Source
        from src.database.session import SessionLocal

        try:
            with SessionLocal() as db:
                for chunk in range(0, len(ids), 500):
                    q = db.query(Source.id, Source.domain, Source.name, Source.rss_url).filter(Source.id.in_(ids[chunk:chunk + 500]))
                    for sid, domain, name, rss_url in q:
                        now_of[int(sid)] = (domain, name, rss_url)
        except Exception as exc:  # noqa: BLE001 - the recorded names still make a usable list
            log_failure(_LOG, "reading the current source names for the cleared-values list failed", exc, level=logging.WARNING)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(_FLOOR_CSV_COLUMNS))
    writer.writeheader()
    for i in rec["items"]:
        if not isinstance(i, dict) or i.get("field") not in ("country", "reliability_score"):
            continue
        domain, name, rss_url = now_of.get(i.get("source_id"), (i.get("domain"), i.get("name"), i.get("rss_url")))  # type: ignore[arg-type]
        row = {
            "name": name,
            "domain": domain,
            "rss_url": rss_url,
            "country": i.get("old") if i["field"] == "country" else None,
            "reliability_score": i.get("old") if i["field"] == "reliability_score" else None,
            "cleared_field": i["field"],
            "cleared_by": i.get("step"),
            "cleared_at": rec.get("at"),
            "value_now": i.get("new"),
        }
        writer.writerow({c: csv_safe_cell(row.get(c)) for c in _FLOOR_CSV_COLUMNS})
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=open-omniscience-cleared-values.csv"},
    )


@router.post("/floor-cleared/dismiss")
def floor_cleared_dismiss() -> dict:
    """Mark the one-time notice read. The record itself stays (the list can still be downloaded from Settings)."""
    from src.config.kv_store import kv_set_json
    from src.database.migrate import FLOOR_CLEARED_KEY

    rec = _floor_record()
    if rec is None:
        return {"present": False}
    if rec.get("dismissed"):
        return {"present": True, "dismissed": True}
    rec["dismissed"] = True
    kv_set_json(FLOOR_CLEARED_KEY, rec)  # a refused write is the app's KvWriteRefused 503 (src/api/main.py), shown by the UI
    return {"present": True, "dismissed": True}


@router.get("/adopted-settings")
def adopted_settings() -> dict:
    """Row 1487 (R1188): the areas of settings to check, because an import by an earlier version may have taken them from a backup.
    Codes only, never a value; and the names of the AI extractors an import brought that run by themselves (row 1512). Changes nothing."""
    from src.backup.adopted_settings import notice

    return notice()


class AdoptedSettingsSeen(BaseModel):
    files: list[str]  # the settings files the notice was about, as GET /adopted-settings gave them
    prompts: bool = False  # the notice also listed AI extractors


@router.post("/adopted-settings/dismiss")
def adopted_settings_dismiss(body: AdoptedSettingsSeen) -> dict:
    """Mark the one-time notice read, for the files it was about. No setting is touched."""
    from src.backup.adopted_settings import dismiss, notice

    dismiss(body.files, body.prompts)
    return notice()  # a refused write is the app's KvWriteRefused 503 (src/api/main.py), shown by the UI


@router.get("/set-aside-files")
def set_aside_files() -> dict:
    """Row 1028 (R1024): every copy of one of the user's small state files (annotations, collapses, dismissed cards, dismissal reasons) that
    could not be read and was kept aside under a dated name, so Home can say so plainly until the user moves or deletes it. Read by name only;
    no file is opened, and nothing leaves this computer."""
    from src.safety.state_file import set_aside_copies

    return {"copies": set_aside_copies()}
