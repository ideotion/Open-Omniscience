"""
Scheduler API: start/stop the background ingester, run now, edit its config.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The scheduler runs in-process (a daemon thread); these endpoints are the GUI's
control surface. Status reflects the *real* thread state and the last actual run
result -- never a simulated "healthy".
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.api import control_lane
from src.config.machine_floor import machine_floor
from src.database import damage
from src.database.models import Source
from src.database.session import get_db
from src.monitoring.secret_scrub import http_detail, log_failure
from src.monitoring.server_load import server_load
from src.scheduler import storage_guard
from src.scheduler.coverage import DEFAULT_FRESH_WINDOW_HOURS, tag_coverage
from src.scheduler.runner import StartGate, get_scheduler
from src.scheduler.settings import (
    SchedulerSettingsError,
    load_settings,
    retired_mode_disclosure,
    save_settings,
)

_LOG = logging.getLogger("api.scheduler")

router = APIRouter(prefix="/api/scheduler", tags=["scheduler"])


class SchedulerConfigUpdate(BaseModel):
    autostart: bool | None = None
    interval_minutes: int | None = None
    # Continuous collection (default on): passes run back-to-back when online.
    continuous: bool | None = None
    # Bandwidth-governed collection (the user-facing control is download rate):
    #   collect_rate_mode  : "target" | "maximum"
    #   collect_target_kbps: best-effort download-rate goal in kbit/s
    #   collect_parallelism: hard ceiling on concurrent fetches (1 = sequential)
    collect_rate_mode: str | None = None
    collect_target_kbps: int | None = None
    collect_parallelism: int | None = None
    # `mode` is RETIRED (Q1020 = a) and stays DECLARED for the same reason as
    # `scrape_unqualified` below: undeclared, Pydantic would drop it and a caller still
    # sending it would get a 200 that changed nothing. Declared, `save_settings` refuses
    # it by name with the ruling attached.
    mode: str | None = None
    # The markets lane's two opt-ins (Q1020 = a), declared so they are reachable -- the
    # settingUnreachable trap recorded on `wiki_lane_state` below.
    auto_run_market_rules: bool | None = None
    auto_refresh_stat_subscriptions: bool | None = None
    # The three default-on ride-alongs' opt-outs (PF07 = a, R92). Declared for the same
    # settingUnreachable reason: undeclared, Pydantic drops the key and the endpoint answers
    # 200 having changed nothing -- measured on `auto_track_signals` (2026-09-16).
    auto_import_calendars: bool | None = None
    auto_track_law: bool | None = None
    auto_track_signals: bool | None = None
    # Only "" is accepted: the Dismiss button on the retired-mode disclosure.
    retired_mode: str | None = None
    # Only {} is accepted: the Dismiss button on the settings-repair notice (row 94).
    repair_notice: dict | None = None
    max_sources_per_run: int | None = None
    crawl_max_depth: int | None = None
    crawl_max_pages: int | None = None
    select_languages: list[str] | None = None
    select_tags: list[str] | None = None
    select_source_types: list[str] | None = None
    # Opt-in drop-folder export (WP3/RM-06); empty string switches it off.
    export_dir: str | None = None
    # Offline discovery budget per run (WP5/RM-19); 0 disables.
    discovery_per_run: int | None = None
    # WORLD discovery ride-along: countries advanced per online pass (2026-07-15
    # "background and automated" ruling); 0 disables. Finds stay DISABLED for review.
    world_discovery_per_pass: int | None = None
    # R773 (2): the never-judged backlog at which the ride-along pauses (global) and passes a
    # country over (per country); 0 switches a bound off.
    world_discovery_backlog_bound: int | None = None
    world_discovery_country_backlog_bound: int | None = None
    # QUALIFICATION ride-along (0.3 CLOSE GATE ruling): candidate sources trial-fetched +
    # judged per online pass, like the world-discovery ride-along; 0 disables.
    qualification_per_pass: int | None = None
    # RE-VERIFICATION budget, separate on purpose (2026-09-04 ruling): sharing one budget
    # with new candidates is what made the re-qualification ladder unreachable behind a
    # backlog. 0 disables re-verification. Absent from this model = silently unwritable,
    # since save_settings only sees the fields the body declares.
    qualification_recheck_per_pass: int | None = None
    # Grow the two budgets above to the machine (R95); off pins them exactly.
    qualification_budget_auto: bool | None = None
    # SCRAPING SCOPE. Absent from this model = silently unwritable, the trap named on
    # qualification_recheck_per_pass above.
    #
    scrape_app_provided_only: bool | None = None
    # `scrape_unqualified` is RETIRED (Q1101 = a, 2026-09-15). It stays DECLARED on
    # purpose: Pydantic drops an undeclared key silently, so removing it would make a
    # caller still sending it get a 200 that changed nothing -- the accepted-and-discarded
    # shape the 2026-09-16 `auto_track_signals` lesson names as worse than a refusal.
    # Declared, it reaches `save_settings`, which refuses it BY NAME with the ruling
    # attached. Do not delete this line thinking it is dead.
    scrape_unqualified: bool | None = None
    # Optional per-language cadence lever (default OFF): a {lang: weight} target
    # the operator opts into; {} or omitted keeps the pure random rotation.
    language_equilibrium: dict | None = None
    equilibrium_floor: float | None = None
    # Opt-in per-country PRIORITY LADDER (default OFF): a {country: weight} map so chosen
    # countries scrape FIRST under constrained bandwidth. Orders only, never excludes.
    country_priority: dict | None = None
    # COUNTRY-DATA ride-along (2026-07-24 Session A §2): curated World-Bank indicators
    # bootstrapped per online pass (never-yet-fetched ones only); 0 disables.
    country_data_per_pass: int | None = None
    # §8 crawl-by-default (2026-07-24 PR766 throughput brief C3): a bounded crawl
    # sub-pass over qualified sources, the lane's lowest rung; default ON.
    # crawl_per_pass=0 disables the supplement. Its caps are crawl_max_depth/pages above.
    crawl_supplement: bool | None = None
    crawl_per_pass: int | None = None
    # THE WIKIPEDIA LANE'S RUN STATE (Q702's NOTE): "running" | "halted" | "stopped".
    # DECLARED HERE ON PURPOSE. ``net-hosts.js``'s own header records the trap this
    # line avoids: a field that exists on the settings dataclass and is honoured by
    # save_settings, but is NOT declared on this request model, is DROPPED by Pydantic
    # -- and the endpoint then returns 200 having changed nothing, so the operator is
    # told their opt-out succeeded when it did not. That is the ``settingUnreachable``
    # state the table has a flag for, and it is a worse failure than no control at all.
    wiki_lane_state: str | None = None
    # DECLARED, or ``model_dump(exclude_unset=True)`` drops them and the wizard's
    # answers never reach ``save_settings`` -- the recorded settingUnreachable trap.
    wiki_lane_editions: list[str] | None = None
    wiki_lane_budget_gb: int | None = None
    wiki_lane_wizard_done: bool | None = None
    # The walk's switch (Q701 = c). Declared for the same settingUnreachable reason.
    wiki_walk_enabled: bool | None = None
    # WARM's switch, declared for the same reason.
    wiki_warm_enabled: bool | None = None


def _status_payload() -> dict:
    from src.ingest import kill_switch_active

    status = get_scheduler().status()
    # Network state rides every scheduler response so the UI repaints the
    # airplane toggle IMMEDIATELY on implicit transitions (a collect start
    # clears the kill switch server-side) instead of waiting for the 5 s poll.
    status["online"] = not kill_switch_active()
    # S1.3 (2026-09-02 ruling 1): the memory-floor verdict rides every scheduler
    # response for the same reason ``online`` does -- the caveat must be visible
    # BESIDE the collection state, not behind a separate poll the UI might never
    # make. Measured at ~107 us per call (one /proc/meminfo read), so this is
    # cheap enough to recompute rather than cache: a STALE available reading is
    # precisely the wrong thing on a machine whose memory is moving.
    status["machine_floor"] = machine_floor()
    # S3.4 (2026-09-02 ruling 7): the server's own load reading rides the same
    # already-polled response, for the reason `online` and `machine_floor` do --
    # behind a separate poll it is a disclosure nobody reads. It is a DISCLOSURE
    # only: the client backs off on what IT observes (its own latencies and the
    # 429/503 it was served), because a server too loaded to answer cannot tell
    # anyone it is loaded.
    status["server_load"] = server_load()
    # THE WIKIPEDIA LANE'S STATE, AND WHETHER ANYTHING IS ACTING ON IT (Q702's NOTE).
    #
    # TWO FIELDS, NOT ONE, and the second is the honest half. `state` is what the
    # operator chose; `active` is whether a collector is currently acting on that
    # choice. They are not the same fact, and on this build they DIFFER: the lane's
    # stream client, its storage and its consent gate are built, and no scheduler job
    # constructs one yet (S04-09's S4). A toggle that read only `state` would tell an
    # operator "running -- every edit arrives as it happens" while nothing was
    # connected, which is the shape of a control that claims a capability it does not
    # have. `reason` names what is missing, so the UI can say it rather than imply it.
    status["wiki_lane"] = _wiki_lane_block()
    return status


def _wiki_lane_block() -> dict:
    """What the operator chose for the Wikipedia lane, and what is acting on it.

    ``active`` is computed, never stored: the day a scheduler job owns a stream, this
    is the one place that has to learn about it, and every surface reading the status
    becomes correct at once.
    """
    from src.scheduler.settings import WIKI_LANE_STATES, load_settings
    from src.wiki.lane_state_record import last_change as wiki_lane_state_change
    from src.wiki.stream import live_streams

    state = getattr(load_settings(), "wiki_lane_state", "running")
    # MEASURED, not asserted. ``live_streams()`` is maintained by the read loop
    # itself, so this is true in both directions: false while nothing runs one, and
    # true the moment something does, without anyone remembering to come back here.
    live = live_streams()
    if state not in WIKI_LANE_STATES:
        # A persisted value this build does not know. Reported as itself rather than
        # coerced: the UI refuses to draw an unknown state, which is better than
        # either of us guessing.
        return {
            "state": state,
            "active": bool(live),
            "reason": "unknown-state",
            "states": list(WIKI_LANE_STATES),
        }
    settings_block = _wiki_lane_settings_block()
    # A stream that is registered but whose connections keep failing is WAITING, and
    # says on what (Q1014, S04-08's S5): a refused or dead proxy holds it, and it
    # retries rather than going direct. Read from the stream's own counters, which
    # clear on the next event, so the reason cannot outlive the wait.
    stream = (settings_block.get("service") or {}).get("stream") or {}
    waiting = bool(live) and bool(stream.get("consecutive_failures"))
    return {
        **_wiki_lane_hold_block(),
        "state": state,
        "active": bool(live),
        # A literal token, never prose: the sentence is composed by the UI through
        # OOI18N.t and ships x12, because this reaches a caveat surface. Absent while
        # a stream IS running and connected -- there is nothing to explain then.
        #
        # ``no-collector-yet`` WAS the honest answer while nothing in this tree
        # constructed a stream. A collector exists now, so leaving that token would be
        # the same overclaim in reverse: an operator told the feature is unbuilt while
        # their own airplane mode is what is holding it. The reason is MEASURED --
        # each branch reads a real fact, and none of them guesses.
        "reason": _wiki_lane_reason(state, bool(live), waiting=waiting, held=_wiki_lane_held()),
        # The failure itself, verbatim, only while waiting: the one fact an operator
        # needs to fix their proxy, and never a stale one from a wait that ended.
        "waiting_on": stream.get("last_failure") if waiting else None,
        "editions_live": sorted({code for editions in live for code in editions}),
        "states": list(WIKI_LANE_STATES),
        # WHEN the lane left running and through which door (field test 2026-11-14 row
        # 73), only while it is not running: a lane held off for days must be told apart
        # from one that is quiet. ``None`` when the app holds no record of the change.
        "state_change": wiki_lane_state_change() if state != "running" else None,
        **settings_block,
    }


def _wiki_lane_held() -> bool:
    from src.wiki.service import lane_hold

    return lane_hold() is not None


def _wiki_lane_hold_block() -> dict:
    """R772(a): while the lane is held by a transport change, WHY (``held_by``: ``protected``, ``unprotected``, ``proxy`` or
    ``settings``), what a click on the stream button would start it over (``resume_transport``: ``proxy``, ``direct`` or
    ``settings``, the last meaning nothing could be sent), and the token the click sends back so a change in between is refused.
    Empty while it is not held. Never a proxy address or a digest of one."""
    from src.safety.transport_watch import display_token, mode_now, resume_transport
    from src.wiki.service import lane_hold

    hold = lane_hold()
    if hold is None:
        return {}
    tid = mode_now()
    return {
        "held_by": hold.get("held_by"),
        "held_at": hold.get("at"),
        "resume_transport": resume_transport(tid),
        "resume_token": display_token(tid),
    }


def _wiki_lane_reason(state: str, live: bool, *, waiting: bool = False, held: bool = False) -> str | None:
    """WHY nothing is streaming, in one token the UI translates. ``None`` when it is."""
    from src.ingest import kill_switch_active

    if held and state == "running":
        # R772(a), before airplane mode: going online does not lift it, so naming airplane mode would send the operator to the
        # wrong button. The stream button resumes it, and the status says over which transport.
        return "transport-held"
    if live:
        # Registered is not connected: ``transport-waiting`` while its connections fail.
        return "transport-waiting" if waiting else None
    if state != "running":
        # The state itself is the explanation; a second one beside it would be noise.
        return None
    if kill_switch_active():
        # NAMED AS OURS (invariant #14e's corollary): airplane mode is this app
        # refusing, and an operator sent looking at Wikimedia for their own setting is
        # exactly the failure that corollary was written from.
        return "airplane-mode"
    return "not-started"


def _wiki_lane_settings_block() -> dict:
    """The operator's own choices for the lane, with the budget MEASURED against disk.

    Degrades to an absence rather than a 500: a status panel that cannot render
    because a lane file is missing is worse than one that says the lane has not run.
    """
    from src.scheduler.settings import load_settings
    from src.wiki.service import lane_service_status

    settings = load_settings()
    editions = tuple(getattr(settings, "wiki_lane_editions", ()) or ())
    out: dict = {
        "editions": list(editions),
        "budget_gb": int(getattr(settings, "wiki_lane_budget_gb", 150)),
        "wizard_done": bool(getattr(settings, "wiki_lane_wizard_done", False)),
        "walk_enabled": bool(getattr(settings, "wiki_walk_enabled", False)),
        "warm_enabled": bool(getattr(settings, "wiki_warm_enabled", False)),
        "service": lane_service_status(),
    }
    try:
        from src.versioned.store import lane_file_bytes
        from src.wiki.tiers import budget_state

        out["budget"] = budget_state(
            total_gb=out["budget_gb"],
            disk_bytes=lane_file_bytes("wiki"),
            editions=max(1, len(editions)),
        ).as_dict()
    except Exception as exc:  # noqa: BLE001 - a status panel must not 500
        out["budget"] = {
            "measured": False,
            "reason": f"the lane's size could not be read: {type(exc).__name__}",
        }
    return out


@router.get("/status")
def scheduler_status() -> dict:
    """Live scheduler state: running, in-progress, last/next run, last result."""
    return _status_payload()


@router.get("/activity")
def scheduler_activity() -> dict:
    """The collection-activity panel (the top-bar chip's detail view): live run
    progress (domains only), the next pass's targets + an honest duration
    estimate (method stated), and per-host transfer rates measured from the
    app's OWN fetches — never OS-wide counters.

    Carries ``online`` exactly as every other scheduler response does
    (``_status_payload``): the task-manager page paints its airplane toggle and its
    Schedule state from THIS route, and an absent key read as "online", so in airplane
    mode the page told the operator the opposite of the truth (the 2026-09-26 delegated
    click-through, row T, P1)."""
    from src.ingest import kill_switch_active

    # No ``Depends(get_db)``: a poll must never wait on the database pool (it answered 500 after
    # the pool's 30 s timeout on nine field instances). The plan comes from the last good
    # preview, labelled with its age (src/scheduler/plan_cache.py).
    out = get_scheduler().activity()
    out["online"] = not kill_switch_active()
    return out


@router.get("/coverage")
def scheduler_coverage(
    fresh_window_hours: int = Query(DEFAULT_FRESH_WINDOW_HOURS, ge=1, le=8760),
    db: Session = Depends(get_db),
) -> dict:
    """Per-tag scraping coverage — which tags have been reached, how many
    sources remain, at what percentage — built only from the collector's own
    fetch timestamps (reach + freshness, never a completion claim or a score).
    """
    return tag_coverage(db, fresh_window_hours=fresh_window_hours)


@router.get("/equilibrium")
def scheduler_equilibrium(db: Session = Depends(get_db)) -> dict:
    """The optional per-language cadence lever (DEFAULT OFF): current corpus
    language shares vs the operator's target, and the resulting pace (re-check
    multiplier per language). Read-only — the target is set via PUT /config.
    """
    from src.scheduler.equilibrium import (
        PRESETS,
        corpus_language_shares,
        language_pace,
        normalize_target,
    )

    s = load_settings()
    shares = corpus_language_shares(db)
    target = normalize_target(s.language_equilibrium)
    pace = language_pace(shares, s.language_equilibrium, floor=s.equilibrium_floor)
    rnd = lambda m: {k: round(v, 4) for k, v in m.items()}  # noqa: E731
    return {
        "enabled": bool(target),
        "floor": s.equilibrium_floor,
        "corpus_shares": rnd(dict(sorted(shares.items(), key=lambda x: -x[1]))),
        "target": rnd(target),
        "pace": rnd(pace),
        "presets": PRESETS,
        "method": (
            "Pace = min(1, target_share / corpus_share) per language, floored; "
            "an over-represented language is re-checked less often. Corpus shares "
            "are stored-article counts by language. Counts only, no score."
        ),
        "caveat": (
            "Off by default. A cadence nudge, never an exclusion — a hard "
            "freshness floor keeps every source re-checked within the cap. The "
            "presets are one dated measure of a contested quantity, not the app’s "
            "opinion; the target is whatever the operator sets."
        ),
    }


def _resume_wiki_lane() -> None:
    """Resume the Wikipedia run after the operator went online by THIS route (R117).

    ``/start`` and ``/run-now`` clear the kill switch exactly as the airplane button does, so
    they owe the lane the same thing: when its switch says running, it runs again. Without it a
    lane that the kill switch had ended stayed dead after Start (one instance in the October
    bundles shows collection stopped and started and no lane row afterwards; what had ended
    that lane could not be read from them). It never brings the
    app online -- the caller has just done that on the operator's click -- and
    ``start_wiki_lane`` refuses unless the setting says running. Never raises.
    """
    import os

    if os.getenv("OO_NO_SCHEDULER", "0") == "1":
        return
    try:
        from src.wiki.service import start_wiki_lane

        start_wiki_lane()
    except Exception as exc:  # noqa: BLE001 - a lane hiccup must never fail the start
        log_failure(_LOG, "could not resume the Wikipedia lane after the start", exc, level=logging.WARNING)


_NETWORK_AFTER_REFUSAL = {
    # The two sentences the refusal ends with (R756), each one locale key, so the UI says in the reader's language what the network is
    # doing now. Which one is decided by reading the switch AFTER the refusal, never assumed from what the route meant to do.
    True: "Airplane mode is on, as it was before this start.",
    False: "The network stays on, as you had set it before this start.",
}

#: The reason a start that made its thread is refused all the same: a Stop (the Stop button, the airplane toggle, a panic) engaged the
#: switch while the thread was being made, and a Stop is never undone by a start that began before it. A locale key.
_STOPPED_DURING_START = "Collection was stopped while it was starting, so the network was not opened."
#: The network sentence that goes with it: the switch is engaged now because of that Stop, whatever it was before this request.
_STOP_KEPT = "Airplane mode is on: the Stop is kept."


def _refusal(reason: str, engaged: bool, network: str | None = None) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "error": reason,
            "kill_switch": "engaged" if engaged else "off",
            "network": network or _NETWORK_AFTER_REFUSAL[engaged],
        },
    )


def _start_opening_the_network(call: Callable[[StartGate], bool], refused: str) -> bool:
    """Make the collection thread, THEN open the network; a start that does not start opens nothing (R756).

    ``call`` is the scheduler's ``start`` or ``run_now``, given a gate its thread waits on. The kill switch is cleared only after it returns
    ``True`` (a thread was made), and the gate is set after that, so:

    - a refused start (the thread could not be made, ``RuntimeError``) leaves the switch in the state it had immediately before this
      request, engaged or not, with no moment in between when anything could fetch;
    - a start that makes no thread (``False``: the loop already runs, a run is in flight, an exclusive operation holds the machine) opens
      nothing either -- it leaves the switch as it found it, so a pass still winding down after a Stop is not handed the network back;
    - a Stop that lands while the thread is being made wins: the clear happens only if the switch was not engaged since this request
      began (:func:`src.ingest.clear_kill_switch_unless_engaged_since`), and otherwise the request is refused, saying so;
    - a start that works runs its first pass with the switch already clear.

    STATED LIMIT: an exclusive operation's hold answers ``False`` and remembers the start for its resume, which gives way to an engaged
    switch -- so an API caller who asks for a start while offline AND during an import gets ``started: false`` and no start afterwards. The
    UI never does this (its consent popup goes online first, through the airplane button).

    A switch the operator had cleared before (the airplane button, which the UI's consent popup presses before it calls this route) stays
    clear: this route never engages it, it only declines to clear it. Nothing is persisted, so a process that dies between the thread and
    the clear boots in airplane mode like any other (the boot engage, src/api/main.py), which is the refused state. Any other exception is
    not a refusal and still answers the unhandled error -- with the switch untouched, too.
    """
    from src.ingest import (
        activate_kill_switch,
        arrival_epoch,
        clear_kill_switch_unless_engaged_since,
        kill_switch_active,
        note_operator_crossed_online,
    )

    gate = StartGate()
    epoch = arrival_epoch()  # when the request was sent, not when its turn came (row 1337)
    opened = False
    try:
        try:
            started = call(gate)
        except RuntimeError as exc:
            # The thread could not start (R393): nothing runs, and the Wikipedia lane is not resumed as if collection had begun. A conflict
            # the operator can retry, never an unhandled 500. The detail says what the network is doing now, read from the switch itself.
            log_failure(_LOG, refused, exc, level=logging.WARNING)
            raise _refusal(http_detail(exc), kill_switch_active()) from exc
        if started:
            if not clear_kill_switch_unless_engaged_since(epoch):
                _LOG.warning("%s: a Stop engaged the kill switch while the thread was being made; the network stays closed", refused)
                raise _refusal(_STOPPED_DURING_START, True, _STOP_KEPT)
            try:
                note_operator_crossed_online()  # an explicit start IS crossing online
            except BaseException:
                # The thread is about to be cancelled (finally): a network opened for a start that will not run is closed again.
                activate_kill_switch()
                raise
            opened = True
    finally:
        # Never leave a thread waiting: on every path out of here the gate is decided. Opened only when the network was opened for it;
        # on any other path the thread (if one was made) returns without running, so nothing runs under a switch this route did not clear.
        if opened:
            gate.open()
        else:
            gate.cancel()
    return started


@router.post("/start", dependencies=[Depends(control_lane.refuse_if_gone)])
def scheduler_start() -> dict:
    """Start the background ingestion loop (the first run begins immediately)."""
    from src.scheduler import memguard

    # An explicit start is a USER ACTION: release a paused-low-memory latch and
    # try again (the guard re-trips after fresh sustained samples if memory is
    # still genuinely low — a retry, never a permanent override).
    memguard.memory_guard.reset(reason="operator started collection")
    # Likewise the storage guard: a RETRY -- it re-trips after fresh over-limit samples if the
    # WAL is still pinned or the drive still nearly full. The button that FORCES collection on
    # while a limit holds is /storage-guard/resume (R112), not this; an override that is still
    # needed (its cause is still over the limit, or cannot be read against it) is left alone:
    # collection runs under it and there is nothing to retry.
    storage_guard.storage_guard.reset(reason="operator started collection")
    # And the database-damage latch (database/damage.py): a RETRY too. The record of the incident
    # stays, and the first failed read puts the pause back.
    damage.retry_for_collection_start("operator started collection")
    started = _start_opening_the_network(
        lambda gate: get_scheduler().start(gate=gate),
        "collection start refused: the scheduler thread could not start",
    )
    _resume_wiki_lane()
    return {"started": started, **_status_payload()}


@router.post("/stop")
async def scheduler_stop_route() -> dict:
    """Stop collection without ever waiting behind another request (row 1337): the switch is set here, before this function waits for anything."""
    from src.ingest import end_what_the_switch_stops, engage_kill_switch

    engage_kill_switch()
    ended = control_lane.at_once(end_what_the_switch_stops)
    done = control_lane.in_order(lambda: scheduler_stop(engaged=True))
    await ended
    late = {"stopped": False, "still_stopping": True, "detail": control_lane.STILL_STOPPING}  # and no status: reading it may meet the same stuck lock (row 1495)
    return await control_lane.say_if_an_install_goes_on(await control_lane.within(done, late))


def scheduler_stop(*, engaged: bool = False) -> dict:
    """Stop the background ingestion loop. ``engaged``: the route has set the switch already (set again here it would undo a later press to go online) and waits for a
    stopping AI install itself."""
    # KILL SWITCH (§0.5): refuse every further fetch immediately, then stop the
    # loop. The one in-flight request finishes; nothing else leaves the machine.
    from src.ingest import activate_kill_switch

    if not engaged:
        activate_kill_switch()
    stopped = get_scheduler().stop()
    out = {"stopped": stopped, **_status_payload()}
    # Row 1026 (R1023): the Stop button goes offline, so its answer waits for the AI install it stopped, as the airplane toggle does
    from src.llm.install_transport import offline_answer_wait

    if not engaged and offline_answer_wait():
        out["ai_install_still_running"] = True
    return out


@router.post("/run-now", dependencies=[Depends(control_lane.refuse_if_gone)])
def scheduler_run_now() -> dict:
    """Trigger one immediate run. Returns started=False if a run is already active."""
    from src.scheduler import memguard

    # A user-triggered run releases a paused-low-memory latch (see /start).
    memguard.memory_guard.reset(reason="operator ran collection now")
    storage_guard.storage_guard.reset(reason="operator ran collection now")
    damage.retry_for_collection_start("operator ran collection now")
    # STATED LIMIT, narrowed by R756: a refused run (its thread could not start) leaves the kill switch as it found it -- see
    # ``_start_opening_the_network``. The latch resets above stay done: they open nothing to the network, and the operator's next click
    # retries. ``run_now`` may have started the storage-guard supervisor, which keeps running (it needs no run and fetches nothing).
    started = _start_opening_the_network(
        lambda gate: get_scheduler().run_now(gate=gate),
        "run now refused: the scheduler thread could not start",
    )
    _resume_wiki_lane()
    return {"started": started, **_status_payload()}


@router.post("/memory-guard/resume")
def memory_guard_resume() -> dict:
    """Release the paused-low-memory latch explicitly (P0.3 E3 user action).

    The guard re-engages after fresh sustained over-threshold samples if
    memory is still genuinely low — this is a retry, never an override of the
    measurement. Status (incl. the guard's numbers) rides the response.
    """
    from src.scheduler import memguard

    memguard.memory_guard.reset(reason="operator resumed via the API")
    return _status_payload()


@router.post("/storage-guard/resume")
def storage_guard_resume() -> dict:
    """The operator's override of the storage guard's pause ("Resume anyway", R112).

    Collection continues although the WAL limit or the drive reserve is still exceeded. It
    ends by itself when the cause clears, when a limit it was not granted for trips (a second
    limit), when free space cannot be read for ``trip_after`` samples in a row, when free space falls to
    the override floor (``max(128 MiB, the log's size)``) and when a write fails for want of
    space. It is REFUSED (with a sentence frame, nothing changes) while a write has just
    failed, when free space cannot be read, or when it is already at or below the floor; the
    status payload's ``storage_guard.override_refusal`` previews that answer from the last
    sample, so the page offers the button only when that sample says it would be granted. It
    is also refused, with its own
    sentence (kind ``supervisor``), when the guard's supervisor is not running and cannot be
    started: an override is granted only while something reads the floor between passes. A
    refusal the last sample already shows (held, unreadable, at or below the floor) is the one
    given, because it is the more specific fact. Loopback only, no egress. The response
    carries the status payload and ``storage_guard_override`` = ``{engaged, overridden,
    refused}``.
    """
    guard = storage_guard.storage_guard
    # An override already in force needs no supervisor check for a stale click (the supervisor is
    # gone only in the shutdown window): the refusal is for a NEW grant.
    if guard.enabled() and guard.engaged and not guard.state().get("overridden"):
        from src.scheduler import runner

        runner._ensure_storage_supervisor()  # idempotent; a failure is logged, never raised
        if not storage_guard.supervisor_running():
            _LOG.warning(
                "storage guard override refused: its supervisor is not running and could not be started"
            )
            # The click's answer only: the status poll's own preview (``override_refusal``) does not
            # know about a dead supervisor, so the button stays and a further click is refused with
            # the same true sentence.
            refused = guard.state().get("override_refusal") or {
                "kind": "supervisor",
                "frame": storage_guard.FRAME_OVERRIDE_NO_SUPERVISOR,
                "vars": {},
            }
            return {
                **_status_payload(),
                "storage_guard_override": {"engaged": True, "overridden": False, "refused": refused},
            }
    result = guard.override(reason="operator resumed via the API")
    return {**_status_payload(), "storage_guard_override": result}


@router.get("/targets")
def scheduler_targets(db: Session = Depends(get_db)) -> dict:
    """How many (and which) sources the current selection will scrape (the press lane).

    Shows the matched count vs total enabled, what will actually run this pass
    (capped by max_sources_per_run), a sample, and a breakdown by language and
    source_type — so "what gets scraped" is never a mystery.
    """
    from collections import Counter

    from src.scheduler.runner import select_sources

    s = load_settings()
    base = select_sources(db, s)
    matched = base.count()
    total_enabled = db.query(Source).filter_by(enabled=True).count()
    sample_rows = base.limit(25).all()
    by_lang: Counter = Counter()
    by_type: Counter = Counter()
    for src in base.all():
        by_lang[(src.language or "?")] += 1
        by_type[(src.source_type or "?")] += 1
    return {
        # No ``mode``/``applies`` any more (Q1020 = a): the selection ALWAYS applies,
        # because every pass is the press lane. A client still reading ``applies``
        # would otherwise hide this preview behind a mode that no longer exists.
        "matched": matched,
        "total_enabled": total_enabled,
        # Q1114 = a: `matched` IS the headline predicate (it runs `select_sources`, so it
        # is enabled AND qualified after any scope narrowing). `total_enabled` is a
        # DIFFERENT predicate and is labelled here rather than left to read as the same
        # kind of number -- since Q1101 a source is enabled long before it is admitted, so
        # the gap between the two is ordinary rather than alarming.
        "predicates": {
            "matched": "enabled AND qualified, after any scope narrowing — what this run will reach",
            "total_enabled": (
                "enabled, whatever the verdict — the difference from 'matched' is sources "
                "awaiting a verdict, which collection does not reach"
            ),
        },
        # 0 (the default) = UNBOUNDED: every matched source runs. The old
        # min(matched, cap) reported 0 for every default install (cap=0) — a latent bug.
        "will_process_this_run": (
            matched if s.max_sources_per_run <= 0 else min(matched, s.max_sources_per_run)
        ),
        "max_sources_per_run": s.max_sources_per_run,
        "selection": {
            "languages": s.select_languages,
            "tags": s.select_tags,
            "source_types": s.select_source_types,
        },
        "by_language": dict(by_lang.most_common(20)),
        "by_source_type": dict(by_type.most_common(20)),
        "sample": [
            {
                "name": x.name,
                "domain": x.domain,
                "language": x.language,
                "source_type": x.source_type,
                "has_rss": bool(x.rss_url),
                "tags": [t.strip() for t in (x.tags or "").split(",") if t.strip()],
            }
            for x in sample_rows
        ],
    }


@router.get("/config")
def scheduler_config() -> dict:
    """Current scheduler configuration, plus the disclosure owed for a retired mode."""
    return _config_payload()


def _config_payload() -> dict:
    s = load_settings()
    return {**s.to_dict(), "retired": retired_mode_disclosure(s)}


@router.put("/config")
def scheduler_update_config(update: SchedulerConfigUpdate) -> dict:
    """Apply a partial config update (validated; a running loop picks up changes)."""
    fields = update.model_dump(exclude_unset=True)
    try:
        saved = save_settings(fields, replace_damaged=True)
    except SchedulerSettingsError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    if "wiki_lane_state" in fields and fields["wiki_lane_state"] is not None:
        # A SETTING THAT NOTHING ACTS ON IS A LIE ON A CONTROL. Writing "stopped" and
        # leaving a stream open would show a stopped toggle over a live connection --
        # the exact overclaim the toggle's ``state``/``active`` split exists to
        # prevent, arriving from the other direction. Starting is still gated on being
        # online: ``start_wiki_lane`` refuses when the setting does not say running,
        # and the stream itself refuses BY NAME under the kill switch, so this can
        # never bring the app online.
        _apply_wiki_lane_state(str(fields["wiki_lane_state"]))
    # A damaged stored value was replaced by this save: the fields it did not supply are back at their defaults, and say so.
    # ``written_off`` names the switches the replacement wrote OFF rather than back to their
    # default (row 92): "reset" alone read as "back to default", which for these is "on".
    return {
        **_config_payload(),
        "reset": list(getattr(saved, "reset_fields", []) or []),
        "written_off": list(getattr(saved, "written_off_fields", []) or []),
    }


def _apply_wiki_lane_state(state: str) -> None:
    """Make the process match the setting just written. Never raises into a request."""
    import os

    if os.getenv("OO_NO_SCHEDULER", "0") == "1":
        # Tests and headless runs drive the lane themselves, exactly as they drive
        # the article scheduler.
        return
    try:
        from src.ingest import kill_switch_active
        from src.wiki.service import start_wiki_lane, stop_wiki_lane

        if state == "running" and not kill_switch_active():
            start_wiki_lane()
        else:
            stop_wiki_lane()
    except Exception as exc:  # noqa: BLE001 - a lane hiccup must never fail the setting write
        log_failure(_LOG, f"could not apply the wiki lane state {state!r}", exc, level=logging.WARNING)


class WikiLaneResumeBody(BaseModel):
    #: The token of the transport the stream button named (``resume_token``), sent back with the click (R772(a)).
    transport: str = ""


#: R772(a): the transport changed between the button naming it and the click. Nothing is started; the page reads the status again.
WIKI_TRANSPORT_CHANGED = (
    "The transport changed since this page was drawn, so the stream was not started. Look at the stream button again, then start it."
)


@router.post("/wiki-lane/resume")
def resume_wiki_lane(body: WikiLaneResumeBody | None = None) -> dict:
    """R772(a): the stream button's click on a lane HELD by a transport change. It starts a new lane over the transport the button
    named (the token), or nothing: a click with no token, or a token of another transport, is refused. Sets the lane's state to
    ``running`` (the click is the operator turning it on again). The page asks the go-online consent before it calls this."""
    import hmac

    from src.ingest import kill_switch_active
    from src.safety.transport_watch import UNKNOWN, UNREADABLE_STOP, display_token, mode_now
    from src.wiki.service import lane_hold, resume_held_lane

    if lane_hold() is None:
        raise HTTPException(status_code=409, detail="The Wikipedia stream is not held, so there is nothing to resume.")
    if kill_switch_active():
        raise HTTPException(status_code=409, detail="Airplane mode is on: nothing was fetched. Click the plane in the top bar to go online, then try again.")
    tid = mode_now()
    sent = (body.transport if body is not None else "") or ""
    if not sent or not hmac.compare_digest(sent.encode("utf-8"), display_token(tid).encode("utf-8")):
        raise HTTPException(status_code=409, detail=WIKI_TRANSPORT_CHANGED)
    if tid == UNKNOWN:
        raise HTTPException(status_code=409, detail=UNREADABLE_STOP)
    try:
        save_settings({"wiki_lane_state": "running"}, replace_damaged=True)
    except SchedulerSettingsError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    import os

    started = False
    if os.getenv("OO_NO_SCHEDULER", "0") != "1":
        started = resume_held_lane(tid)
    else:
        from src.wiki.service import clear_hold

        clear_hold()  # tests and headless runs drive the lane themselves
    # "resumed" says whether the hold was lifted, not that the click arrived: when nothing could start (no editions, a build that
    # failed) the hold is put back and the answer says so (the Opus read of row 245).
    return {"resumed": lane_hold() is None, "streaming": bool(started), "wiki_lane": _wiki_lane_block()}


@router.get("/runs")
def scheduler_runs(limit: int = 20) -> dict:
    """The most recent scheduler run reports (one auditable line per run)."""
    from src.scheduler.runlog import recent_runs

    runs = recent_runs(limit=limit)
    return {"count": len(runs), "runs": runs}
