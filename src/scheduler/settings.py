"""
Persisted, GUI-editable scheduler configuration.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Same small-JSON-file pattern as custody/app settings. ``autostart`` is a
retired preference, still read and kept (row 1312): nothing starts from it.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field, fields

_LOG = logging.getLogger(__name__)

SETTINGS_VERSION = "oo-scheduler-settings-1"
# `VALID_MODES` and the `mode` field are RETIRED (Q1020 = a, Q716 = a; brief S04-08 S3).
# The scheduler no longer picks ONE of press / crawl / markets / wiki / law per pass: press
# collection is the pass itself, and every other kind runs BESIDE it as a lane (the
# housekeeping lane in ``runner.py`` for markets, law, hazards, discovery and the crawl
# supplement; the Wikipedia stream on the online seam). A stored ``mode`` is migrated once
# by ``_migrate_retired_mode`` below and disclosed; see ``_RETIRED_MODE_SENTENCES``.
VALID_RATE_MODES = ("target", "maximum")
# Bounds for the download-rate target (kbit/s, decimal kilobits per second): a generous, honest range.
_MIN_TARGET_KBPS, _MAX_TARGET_KBPS = 50, 50_000
# Hard ceiling on concurrent fetches (the governor's upper bound).
_MAX_PARALLELISM = 50
_MIN_INTERVAL, _MAX_INTERVAL = 1, 7 * 24 * 60  # minutes: 1 min .. 1 week

#: The twelve editions the Wikipedia lane follows by default (Q725 = a's "default:
#: all twelve"), in the app's own locale order.
#:
#: SPELLED OUT HERE rather than imported, because this module deliberately has no
#: ``src.`` imports -- it is read on the boot path and a settings file that could not
#: be loaded without pulling in the wiki package would be a boot dependency nobody
#: chose. The duplication is PINNED instead of trusted:
#: ``tests/test_wiki_tiers.py`` asserts this tuple equals
#: ``src.wiki.languages.UI_LOCALE_CODES``, so the two cannot drift apart silently.
WIKI_LANE_DEFAULT_EDITIONS: tuple = (
    "en", "fr", "de", "es", "pt", "ru", "ar", "zh", "ja", "hi", "bn", "id",
)

#: The published default budget, in whole GB, TOTAL for the lane: 150 since ``R53``
#: (2026-09-29), which amended Q707's 20 GB («switch the 20 GB default to 150 GB, while
#: allowing users to lower the default to 20 GB»). Duplicated from
#: ``src.wiki.tiers.DEFAULT_TOTAL_BUDGET_GB`` for the same no-imports reason, and
#: pinned to it by the same test -- and, since S04-08 S4, to the published table's wiki
#: row (``configs/lane_budgets.yml``) by ``tests/test_lane_budgets.py``.
WIKI_LANE_DEFAULT_BUDGET_GB: int = 150

#: The default in force before ``R53``. A settings file written then holds it as the budget
#: whether or not anyone chose it (a save writes every field), so :func:`load_settings` reads
#: it as "never chosen" when no ``wiki_lane_default_seen`` marker says otherwise.
WIKI_LANE_LEGACY_DEFAULT_BUDGET_GB: int = 20

#: What the wizard will accept. Mirrors ``src.wiki.tiers.BUDGET_GB_MIN/MAX``, pinned.
WIKI_LANE_BUDGET_GB_MIN, WIKI_LANE_BUDGET_GB_MAX = 1, 2000


class SchedulerSettingsError(ValueError):
    """Raised when a scheduler settings update carries an invalid value."""


class _DamagedSchedulerSettingsError(SchedulerSettingsError):
    """The stored value is there and cannot be parsed: a user's own save may replace it (``replace_damaged``)."""


@dataclass
class SchedulerSettings:
    """Operator-controlled scheduling preferences."""

    # Read, kept and accepted so an old settings file, a backup and an old caller still load; it starts nothing. The app
    # always starts in airplane mode with collection off (src/api/main.py), so its box is gone (row 1312).
    autostart: bool = False
    interval_minutes: int = 60
    # Continuous collection (maintainer 2026-06-13: "scraping should never
    # stop"). When True (the default), the scheduler runs passes back-to-back
    # with only a short inter-pass gap instead of idling ``interval_minutes``
    # between them — so when the operator is online, collection is permanent.
    # Set False to restore the old run-once-then-wait-``interval_minutes`` cadence.
    continuous: bool = True
    # Collection speed is expressed as a DOWNLOAD-RATE target, not a raw worker
    # count (maintainer ruling 2026-06-16). The bandwidth governor varies how many
    # sources are fetched at once to APPROACH the target — always across DIFFERENT
    # hosts, each on its own Tor circuit, while the single SQLite writer keeps
    # writes serialised. Per-host politeness is never traded for speed: one host is
    # fetched by at most one worker at a time.
    #   collect_rate_mode  : "target" (track collect_target_kbps) | "maximum"
    #   collect_target_kbps: best-effort download-rate goal in kbit/s (target mode)
    #   collect_parallelism: the hard CEILING on concurrent fetches (the governor's
    #                        upper bound). 1 = the sequential loop (governor off).
    # The default is "maximum" (maintainer ruling 2026-07-23: the old 500 kbit/s
    # target deliberately parked workers and left real connections under-used —
    # field-observed as "a few kB/s average"); the governor still backs off
    # automatically under CPU/memory/writer contention (logged in
    # src/monitoring/collect_perf.py) and per-host politeness is untouched, so
    # "maximum" ramps to the ceiling only where the machine and the hosts allow.
    # "target" mode + collect_target_kbps stay available for constrained lines.
    collect_rate_mode: str = "maximum"
    collect_target_kbps: int = 500
    collect_parallelism: int = 50
    # 0 = UNBOUNDED (cover every source / watched item) -- the default. Any cap
    # silently SELECTS which sources to skip, which cannot be justified
    # (maintainer 2026-06-13). A positive value is honoured as a soft cap.
    max_sources_per_run: int = 0
    # The operator's caps on the CRAWL SUPPLEMENT (see ``crawl_supplement`` below). Before
    # Q1020 these bounded the whole-source ``mode="crawl"``; that mode is retired, and the
    # supplement already read them through ``min(..., its own ceiling)``, so they keep a
    # meaning rather than becoming dead fields an operator can still edit.
    crawl_max_depth: int = 2
    crawl_max_pages: int = 50

    # THE MARKETS LANE'S TWO SWITCHES (Q1020 = a). Before the ruling, the operator's own
    # price-extraction rules and the refresh of the statistics figures they SUBSCRIBED to
    # ran only when the scheduler's ``mode`` was "markets" -- a mode that also stopped
    # press collection. The markets lane now runs beside press on every online pass, so
    # both become per-lane switches. An install that WAS in markets mode is migrated to ON
    # for both (``_migrate_retired_mode``), so nobody's collection narrows. The bundled
    # commodity and index feeds are not behind either switch: they have ridden the lane on
    # every pass since 2026-07-24 and still do.
    #
    # The two DEFAULTS differ, and each has its own reason:
    #   * the price rules default OFF -- that is what every install outside the retired
    #     markets mode was doing, and the pages they fetch are whatever the operator typed;
    #   * the statistics refresh defaults ON -- the maintainer's ruling R31 (2026-09-25,
    #     «turn it on by default»). It is what ruling #12 (2026-06-17) asked for in the
    #     first place ("add a scheduled auto-refresh of vintages"), and its egress is
    #     bounded by construction: only figures the operator fetched and left enabled, each
    #     at most once per its own interval (30 days by default), at most 50 per pass
    #     (``stats.subscriptions.refresh_due``), and never under the kill switch.
    # A default reaches only a blob WITHOUT the key. A blob saved between PR #1178 and R31
    # carries the old ``False`` like any other stored choice, and nothing re-flips it: a
    # stored value is the operator's, and this module cannot tell a default that was
    # written down from a box that was unticked on purpose.
    auto_run_market_rules: bool = False
    auto_refresh_stat_subscriptions: bool = True

    # Which retired ``mode`` this install was migrated FROM ("" = none, or dismissed).
    # Kept so the disclosure survives the first save -- the migration drops ``mode`` from
    # the stored blob on that save, and a disclosure that vanished before the operator
    # opened the panel would be the silent change it exists to prevent. Not settable to
    # anything but "" (the Dismiss button); see ``save_settings``.
    retired_mode: str = ""

    # What the last repair of an unreadable settings blob changed (row 94, field test
    # 2026-11-14): ``{"at", "reset", "written_off"}``, empty when there was none or the
    # operator dismissed it. Persisted, like ``retired_mode``, because the repair happens on
    # a save the operator may have made from anywhere (the top-bar speed knob included), and
    # the panel that would show it may not be open: a notice that lived only in that one
    # response would be gone before anyone read it. Settable to nothing but ``{}`` (Dismiss).
    repair_notice: dict = field(default_factory=dict)

    # Source selection for rss/crawl runs (empty list = no filter on that facet).
    # Sources are always also filtered to enabled=True. Tags match ANY (substring).
    select_languages: list[str] = field(default_factory=list)
    select_tags: list[str] = field(default_factory=list)
    select_source_types: list[str] = field(default_factory=list)

    # Opt-in drop-folder export (WP3/RM-06): after each run, the new-articles
    # delta is written into this LOCAL folder (envelope JSON). Empty = off
    # (the default) -- no file is ever written unless the operator sets it.
    export_dir: str = ""

    # Offline source-discovery budget per run (WP5/RM-19): how many candidates
    # the citation/catalog channels may stage per scheduler run. 0 disables
    # discovery entirely. Network channels do not exist here by design.
    discovery_per_run: int = 10

    # WORLD source-discovery ride-along (maintainer ruled 2026-07-15: source
    # discovery should be "background and automated"): how many COUNTRIES the
    # persisted world-discovery cursor advances per online collection pass,
    # through the same guarded transport as the pass itself. Every find stays a
    # DISABLED source for review (automation covers discovery, never enabling).
    # 0 disables the ride-along; the manual Diagnostics job remains either way.
    world_discovery_per_pass: int = 2

    # THE BACKLOG BOUNDS (R773 (2), row 249). Discovery adds a country's finds in one go (some
    # 270 on average: 66.7k candidates over ~250 countries, the largest field count measured) and
    # qualification judges a few per pass, so with no bound the line of candidates nobody has
    # checked only grows -- 25,281 of them, every one with 0 articles, in the 11-14 field press.
    # The ride-along PAUSES while the never-judged candidates number at least
    # `world_discovery_backlog_bound`, and RESUMES by itself once judging brings them below it;
    # a country already holding at least `world_discovery_country_backlog_bound` of them is
    # passed over (and asked again later) while the others go on. Nothing is ever deleted.
    # 2,000 is about four days of judging at the shipped 5 per pass and ~96 passes a day; 500
    # is about two average countries. 0 switches a bound off. The manual "Discover sources
    # worldwide" button is the user's own ask and is not held by either bound.
    world_discovery_backlog_bound: int = 2000
    world_discovery_country_backlog_bound: int = 500

    # QUALIFICATION ride-along (0.3 CLOSE GATE ruling: "qualification runs as a
    # background job... like the world-discovery ride-along"): how many candidate
    # sources (never-yet-qualified, then due re-qualifications) the admission gate
    # trial-fetches + judges per online collection pass. 0 disables the ride-along
    # (candidates then simply stay unqualified/disqualified -- never auto-admitted).
    qualification_per_pass: int = 5

    # RE-VERIFICATION budget, DELIBERATELY SEPARATE from `qualification_per_pass`
    # (maintainer ruling 2026-09-04). The two must never share one budget: candidates are
    # selected never-judged-first, and with a backlog of tens of thousands of unqualified
    # sources (42.6k-66.7k measured in the field) a shared budget is always exhausted
    # before a single re-check is reached -- which is exactly why the re-qualification
    # ladder, shipped correct in 2026-07, had never actually run on a field instance.
    # A separate budget makes starvation impossible in BOTH directions by construction,
    # with no ratio to tune and no cross-pass state to keep.
    #
    # The marginal cost is small: re-checks ride the SAME pass, so they reuse its one
    # frozen cohort and its one scoped-metrics query -- what a re-check adds is a few
    # source ids and (for a source with a feed) a mostly-304 conditional GET.
    # Sized from the work: ~3,600 catalog sources on a ~6-month clock is ~20 re-checks a
    # day, and ~4 passes an hour is ~96 passes a day, so 2 per pass carries a corpus an
    # order of magnitude larger than today's. 0 disables re-verification entirely.
    qualification_recheck_per_pass: int = 2

    # The two numbers above are a FLOOR, not a cap (maintainer preference 2026-09-29: no
    # fixed caps; limits follow the hardware). While this is on, each pass runs
    # `qualification.adaptive_pass_budgets` -- as many new candidates and re-checks as
    # the machine's memory and cores carry (no fixed ceiling), and exactly the configured numbers when the
    # machine cannot be read. An explicit 0 still switches that lane off. Turn it off to pin
    # the configured numbers exactly.
    qualification_budget_auto: bool = True

    # SCRAPING SCOPE. `scrape_app_provided_only` narrows collection to the sources that
    # SHIPPED with the app, by their seed-time provenance tag. See
    # catalog.provenance_scope.is_app_provided for why this is an exact-set match and not
    # a prefix one.
    scrape_app_provided_only: bool = False
    #
    # `scrape_unqualified` IS RETIRED (Q1101 = a, 2026-09-15; brief S04-12 S1). It was a
    # 2026-08-03 amendment relaxing the close-gate ruling so collection could reach
    # sources the engine had not judged. Q1101 settles the same question the other way and
    # settles it at the source: a `qualified` verdict now flips `enabled=True`, so
    # qualification IS the admission gate and there is nothing left for a hatch to relax.
    # The field is GONE rather than defaulted-off, because a dormant relaxation of a
    # ruling is a relaxation somebody eventually turns on.
    #
    # A persisted `true` is dropped by `load_settings` and DISCLOSED ONCE (see
    # `_RETIRED_KEYS`): an operator who had opted in is told their setting no longer
    # exists and why, rather than finding collection quietly narrower.

    # Optional per-language cadence lever (default OFF). ``language_equilibrium``
    # is a {lang: weight} TARGET the operator opts into; when set, over-
    # represented languages are re-checked LESS often (never excluded — a hard
    # freshness floor guarantees re-check). Empty {} = OFF = the pure random
    # per-tag rotation, byte-identical. ``equilibrium_floor`` is the minimum pace
    # multiplier (never fully stop a language).
    language_equilibrium: dict = field(default_factory=dict)
    equilibrium_floor: float = 0.2
    # Opt-in per-country PRIORITY LADDER (default OFF): a {iso2: weight>0} map the operator
    # sets so chosen countries scrape FIRST under constrained bandwidth. It only ORDERS,
    # never excludes (ordering != exclusion — the continuous round-robin still covers every
    # source). Empty {} = OFF = the pure stratified order, byte-identical.
    country_priority: dict = field(default_factory=dict)

    # Opt-out for the background hazard-snapshot + weather-signal refresh pass (Wave 4 J).
    # When True (default) each collect pass keeps the local hazard snapshot (the severity
    # alert tier's data) fresh via the consented USGS/GDACS fetch AND re-derives the weather
    # SIGNAL keywords from the corpus (network-free) — both freshness-gated so they are
    # usually no-ops. Set False to leave those stores to the explicit manual endpoints only.
    auto_track_signals: bool = True

    # The other two default-on ride-alongs' opt-outs (PF07 = a, R92; ruled 2026-09-30). The
    # collector already read both through ``getattr(settings, ..., True)`` while this class
    # defined neither, so the default always won and the lanes could not be switched off --
    # a consent control that existed in the source and was a constant at runtime. Now real
    # fields, both default ON (behaviour unchanged for an install that never touches them).
    #   auto_import_calendars: the bundled calendar-feed directory is re-imported each pass.
    #   auto_track_law:        the law documents you watch are polled, and their AI change
    #                          summaries follow (both gated once, at ``_lane_pending_kinds``).
    auto_import_calendars: bool = True
    auto_track_law: bool = True

    # THE WIKIPEDIA LANE'S RUN STATE (Q702's NOTE, ruled 2026-09-15). The label of
    # Q702's answer said "default off"; the note that follows it says "make it
    # default on, and add a toggle on the taskbar ... to allow users to stop / start
    # / halt / resume wikipedia streaming". The working mode's rule for this pair is
    # explicit -- "the label is context; the note is the ruling" -- so the default
    # here is ON, and the field is a STATE rather than a boolean because the note
    # names four verbs, not two.
    #
    #   "running" : the stream is connected (or reconnecting). START and RESUME both
    #               land here; what differs is what the lane PROMISES about the gap.
    #   "halted"  : deliberately paused. The connection is closed and the cursor is
    #               kept, so RESUME continues from the stored Last-Event-ID and the
    #               lane can say honestly whether anything was missed.
    #   "stopped" : off. The connection is closed and nothing reconnects.
    #
    # THE CURSOR SURVIVES BOTH, and that is deliberate: discarding a resume point
    # because an operator pressed stop would turn a reversible choice into data loss.
    # What "stopped" gives up is the PROMISE -- a start after a long stop may find its
    # cursor outside EventStreams' retention, and the lane then records a gap saying
    # so (Q727) rather than resuming as though nothing had happened.
    wiki_lane_state: str = "running"

    # THE FIRST-RUN WIZARD'S TWO ANSWERS (Q725 = a: "Edition choice (default: all
    # twelve) + the storage budget (Q707) + the plain statement of what the lane
    # contacts"). Stored beside the run state because they are the same operator's
    # same decision about the same lane, and a second settings file for two fields
    # is a second thing to keep in step.
    #
    # ``wiki_lane_editions`` is a TUPLE, not a set: the order is the order the wizard
    # showed and the hover lists, and a set would re-order it differently on every
    # process. Empty is REFUSED on the way in (a lane with no editions is a lane that
    # is off, and the toggle already says that honestly).
    wiki_lane_editions: tuple = WIKI_LANE_DEFAULT_EDITIONS
    # Whole GB, TOTAL for the lane. Q707's published default. See
    # ``src/wiki/tiers.py`` for the arithmetic and for why this is a STORAGE cap and
    # never a second rate authority beside the collection-speed governor (Q1012).
    wiki_lane_budget_gb: int = WIKI_LANE_DEFAULT_BUDGET_GB
    # The published default that was in force when these settings were last written. A save
    # writes EVERY field, so a stored budget alone cannot say whether it was chosen or merely
    # the default of its day; this marker can (``_follow_budget_default``). Written on every
    # save, never accepted from a caller.
    wiki_lane_default_seen: int = WIKI_LANE_DEFAULT_BUDGET_GB
    # Whether the operator has been THROUGH the wizard, which is a different fact
    # from whether the values differ from the defaults. An operator who read the
    # three disclosures and pressed "Use the defaults" has consented; one who never
    # saw the screen has not, and the two would be indistinguishable if this were
    # inferred from the values.
    wiki_lane_wizard_done: bool = False
    # THE ``allpages`` WALK'S OWN SWITCH (Q701 = c; S05-06's S2). OFF by default: the walk
    # is a multi-day crawl of every article title in the chosen editions (about 480,000
    # requests for all twelve), and an update must not start that on every machine that
    # happens to have the lane on. It runs only while the lane itself runs, through the
    # lane's own client, so it adds no host and no consent path of its own.
    wiki_walk_enabled: bool = False
    # WARM'S OWN SWITCH (Q707's second tier; S05-06's S1), off by default for the walk's
    # reason: WARM fetches the text of every page the stream reports changed and does not
    # follow, until the lane file holds its share of the budget (``WARM_BUDGET_SHARE``), and
    # an update must not start filling that on every machine that has the lane on. Like the
    # walk it runs only while the lane runs, through the lane's own client.
    wiki_warm_enabled: bool = False

    # COUNTRY-DATA ride-along (2026-07-24 field-feedback Session A §2, ruled: Governments-
    # tab figures should load automatically, not only via the manual "Load standard
    # country data" button): how many curated World-Bank indicators the scheduler
    # bootstraps per online pass (never-yet-fetched ones only — ongoing refresh of an
    # already-loaded indicator is the SEPARATE, already-wired stats.subscriptions.
    # refresh_due). 0 disables the ride-along (the manual button remains either way).
    country_data_per_pass: int = 2

    # §8 CRAWL-BY-DEFAULT (maintainer-ruled 2026-07-24, PR766 throughput brief C3): a
    # HYBRID BUDGETED RUNG, never a mode flip. (The whole-source ``mode="crawl"`` it once
    # sat beside is retired, Q1020 = a; its caps now bound this rung.) When True (the ruled
    # default), a bounded crawl sub-pass runs over ``crawl_per_pass`` qualified sources
    # per online collection pass (least-recently-crawled + feedless-first rotation, the
    # lane's LOWEST bandwidth-ladder rung), reusing crawl_source through the ONE
    # EthicalFetcher -- no new fetch path, same politeness/robots. ``crawl_per_pass=0``
    # disables the supplement entirely (never a selection of which sources to crawl --
    # the rotation covers every qualified source over time, ordering never exclusion).
    crawl_supplement: bool = True
    crawl_per_pass: int = 3

    # ARCHIVE BACKFILL ride-along (2026-07-24 throughput brief, C15/S-E slice 2): how
    # many sitemap-enumerated URLs the persisted backfill cursor advances per online
    # collection pass. Auto-enqueued (bounded ~100-500 pages) when a source QUALIFIES
    # (src.catalog.qualification); a source's FULL history needs an explicit,
    # separate per-source action -- never enqueued by this ride-along. Runs on the
    # ladder's LOWEST rung (below "crawl") so live collection is never starved.
    # 0 disables the ride-along (queued sources simply wait; nothing is lost).
    archive_backfill_per_pass: int = 5

    def to_dict(self) -> dict:
        return asdict(self)


# The ``app_state`` kv key this preference blob lives under (DB-reliability D1).
_KV_KEY = "settings.scheduler"


def _settings_path():
    from src.paths import data_dir

    return data_dir() / "scheduler_settings.json"


def _store():
    """The shared read side (src/config/settings_store.py); only the names below are this module's."""
    from src.config.settings_store import SettingsStore

    return SettingsStore(
        kv_key=_KV_KEY,
        file_name="scheduler_settings.json",
        path_getter=lambda: _settings_path(),
        refusal=SchedulerSettingsError,
        damaged=_DamagedSchedulerSettingsError,
        log=_LOG,
        use_kv_hook=lambda: _use_kv(),
        json_hook=lambda: _read_json_file(),
    )


def _use_kv() -> bool:
    """Use the encrypted ``app_state`` store at the DEFAULT location; honour a redirected
    ``_settings_path`` (test isolation) as JSON instead."""
    return _store().use_kv()


def _read_json_file() -> dict | None:
    return _store().read_json_file()


def _read_raw() -> dict | None:
    """Preferences source of truth: the encrypted ``app_state`` row (D1), falling back to
    (and one-time migrating) the legacy ``scheduler_settings.json`` file."""
    return _store().read_raw()


def _read_raw_strict() -> dict | None:
    """``_read_raw`` for a caller that will REWRITE what it read: a stored row that cannot be read raises SchedulerSettingsError (the class only)
    instead of reading as the defaults, because saving the defaults back over the user's settings is the loss this prevents."""
    return _store().read_raw_strict()


def _coerce_int(value, fallback: int, lo: int, hi: int) -> int:
    """A stored integer clamped to [lo, hi], or ``fallback`` for anything that is not a finite number.

    Row 252: a stored ``1e999`` reads back from JSON as infinity, and ``int(inf)`` raises ``OverflowError``, which no
    caller caught, so one hand-edited or damaged field made every settings read fail. NaN and infinity are not a
    number of anything here, and take the fallback like any other unreadable value.
    """
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return fallback
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError, OverflowError):
        return fallback


def _coerce_float(value, fallback: float, lo: float, hi: float) -> float:
    """A stored number clamped to [lo, hi], or ``fallback`` for anything that is not a finite number (row 252: NaN
    used to come out as ``hi`` or ``lo`` depending on argument order, and infinity as a bound, both silently)."""
    try:
        f = float(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    if not math.isfinite(f):
        return fallback
    return max(lo, min(hi, f))


def _coerce_target(value) -> dict:
    """A {lang: weight} language-equilibrium target → cleaned {lang: float>0}.

    Only positive weights on non-empty lowercased language keys survive; anything
    malformed is dropped. An empty result means the lever is OFF.
    """
    if not isinstance(value, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in value.items():
        try:
            w = float(v)
        except (TypeError, ValueError, OverflowError):
            continue
        key = str(k).strip().lower()
        if key and w > 0 and math.isfinite(w):  # row 252: an infinite weight swallowed every other share
            out[key] = w
    return out


def _coerce_list(value) -> list[str]:
    """Normalise a selection facet to a deduped list of lowercase, non-empty tokens."""
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    out, seen = [], set()
    for item in value:
        token = str(item).strip().lower()
        if token and token not in seen:
            seen.add(token)
            out.append(token)
    return out



def _last_known_wiki_lane_state() -> str | None:
    """The lane's last recorded state, or ``None`` when the app holds no record of it.

    Read from the app's own record of the last change (``src.wiki.lane_state_record``). A
    damaged row is never parsed for it: half-read text is not evidence. The caller keeps
    only a state that does LESS network work than running (see the replacement below).
    """
    from src.wiki.lane_state_record import last_change

    change = last_change()
    state = change.get("state") if change else None
    return str(state) if state in WIKI_LANE_STATES else None


#: The Wikipedia lane's three persistent states (Q702's NOTE). A CLOSED vocabulary:
#: the four verbs the note names are TRANSITIONS between these, not states of their
#: own -- "start" and "resume" both arrive at ``running``, and conflating the verb
#: with the state is how a UI comes to show a fourth thing the backend cannot store.
WIKI_LANE_STATES: tuple[str, ...] = ("running", "halted", "stopped")

# The fields that make a pass reach the network on their own. A replacement of a damaged value (the user's own save) writes the
# ones the save did not supply OFF: the defaults are "on", and a repair must not start network work nobody asked for.
_ONLINE_OFF_ON_REPLACE: tuple[str, ...] = (
    "continuous",
    "auto_track_signals",
    "auto_track_law",
    "auto_import_calendars",
    "crawl_supplement",
    "auto_refresh_stat_subscriptions",
)
# NOT in the tuple, on purpose: the per-pass counts (``discovery_per_run``, ``world_discovery_per_pass``, ``country_data_per_pass``,
# ``archive_backfill_per_pass``) and ``qualification_budget_auto`` are sizes of the work a pass does, not switches that begin one:
# ``continuous`` only sets the gap between passes; a pass starts only when the scheduler is started (Start, going online,
# a resume) or on run-now, and the network is gated by the airplane state besides. Zeroing them would silently switch those lanes off for good.


def _require_wiki_lane_state(value) -> str:
    """Refuse anything outside :data:`WIKI_LANE_STATES`, by name."""
    text = str(value).strip().lower()
    if text not in WIKI_LANE_STATES:
        raise SchedulerSettingsError(
            f"wiki_lane_state must be one of {', '.join(WIKI_LANE_STATES)}, got {value!r}"
        )
    return text


def _coerce_wiki_lane_state(value, default: str) -> str:
    """Read a PERSISTED value, falling back to the default for an unreadable one.

    Distinct from :func:`_require_wiki_lane_state` on purpose. A settings FILE that
    cannot be read must not stop the app booting -- the operator would have no way in
    to fix it -- so a corrupt stored value falls back. An API REQUEST is a live
    instruction from somebody who is watching, and there the refusal is the honest
    answer. The two differ in what a wrong value costs, so they are two functions.
    """
    if value is None:
        return default
    try:
        return _require_wiki_lane_state(value)
    except SchedulerSettingsError:
        _LOG.warning("ignoring an unreadable wiki_lane_state %r; using %r", value, default)
        return default


_EDITION_MAX_LEN = 16


def _require_wiki_lane_editions(value) -> tuple:
    """Refuse anything that is not a non-empty list of edition CODES.

    WHAT THIS CHECKS AND WHAT IT DELIBERATELY DOES NOT. It checks the SHAPE -- a
    non-empty sequence of short lowercase codes, de-duplicated with the operator's
    order kept. It does NOT check that a code names a real Wikipedia edition, because
    that answer lives in ``src.wiki.languages`` and this module has no ``src.``
    imports by design (see :data:`WIKI_LANE_DEFAULT_EDITIONS`). The API layer, which
    already owns ``_validated_wiki``, is where an unknown edition is refused -- said
    out loud so nobody reads this function as the guarantee it is not.
    """
    if isinstance(value, (str, bytes)):
        # A bare string is the classic shape bug here: "en" would iterate into
        # ("e", "n"), two editions that do not exist, and the lane would follow
        # neither. Refused by name rather than iterated.
        raise SchedulerSettingsError(
            "wiki_lane_editions must be a list of edition codes, not a single string"
        )
    try:
        items = list(value)
    except TypeError:
        raise SchedulerSettingsError(
            f"wiki_lane_editions must be a list of edition codes, got {value!r}"
        ) from None
    out: list[str] = []
    for item in items:
        code = str(item).strip().lower()
        if not code or len(code) > _EDITION_MAX_LEN or not code.replace("-", "").isalnum():
            raise SchedulerSettingsError(f"not an edition code: {item!r}")
        if code not in out:
            out.append(code)
    if not out:
        # A lane with no editions follows nothing while reporting itself as running.
        # The toggle already expresses "off" honestly; this would be a second, silent
        # way to say it.
        raise SchedulerSettingsError("wiki_lane_editions must name at least one edition")
    return tuple(out)


def _coerce_wiki_lane_editions(value, default: tuple) -> tuple:
    """Read a PERSISTED value, falling back for an unreadable one. Same reasoning as
    :func:`_coerce_wiki_lane_state`: a settings file must never stop the app booting."""
    if value is None:
        return tuple(default)
    try:
        return _require_wiki_lane_editions(value)
    except SchedulerSettingsError:
        _LOG.warning("ignoring unreadable wiki_lane_editions %r; using %r", value, default)
        return tuple(default)


def _require_wiki_lane_budget_gb(value) -> int:
    """Refuse a budget outside the wizard's bounds, by name rather than clamping.

    A clamp turns a slipped keystroke into a silently tiny lane whose owner finds out
    weeks later; a refusal puts the disagreement on screen while they are looking at
    it. The same function's twin lives in ``src.wiki.tiers.require_budget_gb`` for
    callers that are not settings; the bounds are pinned equal by test.
    """
    try:
        gb = int(value)
    except (TypeError, ValueError):
        raise SchedulerSettingsError(
            f"wiki_lane_budget_gb must be a whole number of GB, got {value!r}"
        ) from None
    if gb < WIKI_LANE_BUDGET_GB_MIN or gb > WIKI_LANE_BUDGET_GB_MAX:
        raise SchedulerSettingsError(
            f"wiki_lane_budget_gb must be between {WIKI_LANE_BUDGET_GB_MIN} and "
            f"{WIKI_LANE_BUDGET_GB_MAX} GB, got {gb}"
        )
    return gb

# Settings that existed once, were REMOVED by a ruling, and may still sit in an
# operator's stored file. Each maps to the sentence an operator gets, ONCE, when their
# stored value is dropped -- because a control that silently stops existing is
# indistinguishable, from the outside, from a control that stopped working.
#
# The disclosure fires only for a value that was actually SET to something other than the
# retired default: an operator who never touched the hatch is told nothing, since nothing
# about their install changed.
_RETIRED_KEYS: dict[str, str] = {
    "scrape_unqualified": (
        "The 'also scrape unqualified sources' setting has been retired (ruling Q1101, "
        "2026-09-15). A source that passes qualification is now enabled for collection "
        "automatically, so there is nothing left for the setting to relax. Every "
        "automatic admission is listed in Settings > Advanced > Quality gates > Admission "
        "audit, where it can be undone."
    ),
}
# Process-global, so one boot emits one disclosure per retired key rather than one per
# `load_settings()` call -- and it is per PROCESS rather than persisted, because a
# disclosure an operator may have missed is worth repeating on the next run and a
# persisted "already told them" flag is a second thing to get wrong.
_RETIRED_DISCLOSED: set[str] = set()


def _disclose_retired(raw: dict) -> list[str]:
    """Drop any retired key's stored value and return the disclosures owed for it."""
    owed: list[str] = []
    for key, sentence in _RETIRED_KEYS.items():
        if key not in raw:
            continue
        # A stored falsy value is the retired default: nothing the operator chose is being
        # taken away, so there is nothing to disclose.
        if not raw.get(key):
            continue
        owed.append(sentence)
        if key not in _RETIRED_DISCLOSED:
            _RETIRED_DISCLOSED.add(key)
            _LOG.warning("retired scheduler setting %r dropped: %s", key, sentence)
    return owed


# THE RETIRED ``mode`` (Q1020 = a, Q716 = a). Not an entry in ``_RETIRED_KEYS`` because
# it differs from those in two ways that matter. Its retired default ("rss") is truthy, so
# "any truthy stored value is disclosed" would tell every install on earth that something
# changed when for almost all of them nothing did. And what the operator is owed depends on
# WHICH mode they were in, because each one maps onto a different lane. One sentence per
# value, each saying what now happens instead; a value outside this table (a corrupt blob
# that the old loader was already ignoring) is dropped without a disclosure, since no
# behaviour the operator chose is being taken away.
_MODE_RETIRED_DEFAULT = "rss"
_RETIRED_MODE_SENTENCES: dict[str, str] = {
    "crawl": (
        "The scheduler's 'Recursive crawl' mode has been retired (ruling Q1020, "
        "2026-09-15). Every pass now reads your sources' feeds again, and crawling "
        "continues beside it as the bounded crawl supplement, within the depth and page "
        "caps you had set. The supplement was switched on for you."
    ),
    "markets": (
        "The scheduler's 'Markets' mode has been retired (ruling Q1020, 2026-09-15). "
        "Markets now run as a lane beside feed collection on every pass, so feed "
        "collection has resumed. Your price-extraction rules and your subscribed "
        "statistics keep refreshing: both were switched on for you below."
    ),
    "law": (
        "The scheduler's 'Law' mode has been retired (ruling Q1020, 2026-09-15). Watched "
        "legal documents are now re-checked by the law lane, beside feed collection, "
        "whenever they are due, so feed collection has resumed."
    ),
    "wiki": (
        "The scheduler's 'Wikipedia (watched pages)' mode has been retired (ruling Q716, "
        "2026-09-15). Wikipedia is now a lane beside feed collection: your watched pages "
        "are followed through the live edit stream in the editions the lane follows, "
        "which the Wikipedia button in the top bar starts and stops. Feed collection has "
        "resumed."
    ),
}


def _migrate_retired_mode(raw: dict, settings: SchedulerSettings) -> None:
    """Map a stored retired ``mode`` onto the lanes, IN PLACE, and record where it came from.

    The mapping is the brief's design note (S04-08 section 6): every lane the old mode
    implied is ON, and press is ON, because Q716 says "beside" -- the four non-default modes
    each STOPPED feed collection, and that is the one behaviour no lane keeps.

    Idempotent and one-time by construction rather than by a flag: it acts only while the
    stored blob still carries ``mode``, and ``save_settings`` writes ``to_dict()``, which no
    longer has the key -- so the first save persists the mapped values and ends it. An
    operator who then switches a mapped lane off is never overridden, because by then there
    is no ``mode`` left to migrate from.

    ``law`` and ``wiki`` map onto nothing to switch: the law lane has no off switch today
    (the OPEN_QUEUE entry on phantom ride-along settings), and the Wikipedia lane's run
    state is the operator's own, newer choice on the top-bar toggle -- overriding a
    "stopped" they pressed because an older setting implied "running" would be this
    migration deciding for them.
    """
    old = raw.get("mode")
    if not isinstance(old, str) or old not in _RETIRED_MODE_SENTENCES:
        return
    if old == "crawl":
        settings.crawl_supplement = True
        if settings.crawl_per_pass <= 0:
            settings.crawl_per_pass = SchedulerSettings().crawl_per_pass
    elif old == "markets":
        settings.auto_run_market_rules = True
        settings.auto_refresh_stat_subscriptions = True
    if not settings.retired_mode:
        settings.retired_mode = old
        if f"mode:{old}" not in _RETIRED_DISCLOSED:
            _RETIRED_DISCLOSED.add(f"mode:{old}")
            _LOG.warning(
                "retired scheduler mode %r migrated: %s", old, _RETIRED_MODE_SENTENCES[old]
            )


def retired_mode_disclosure(settings: SchedulerSettings | None = None) -> list[str]:
    """The sentence owed for this install's retired mode, or nothing.

    Read from the persisted ``retired_mode`` rather than from the raw blob, so it outlives
    the save that drops ``mode`` and ends only when the operator dismisses it.
    """
    s = settings if settings is not None else load_settings()
    sentence = _RETIRED_MODE_SENTENCES.get(s.retired_mode or "")
    return [sentence] if sentence else []


def retired_settings_disclosures() -> list[str]:
    """The disclosures a UI surface should show. Reads the stored file, never a cache, so
    a fresh import that carries the retired key is disclosed too."""
    raw = _read_raw()
    if not raw:
        return []
    return [
        sentence
        for key, sentence in _RETIRED_KEYS.items()
        if raw.get(key)
    ]


def load_settings(*, strict: bool = False) -> SchedulerSettings:
    """Load scheduler settings, falling back to safe defaults."""
    # Function-local: this module takes no module-level src import (tests/test_wiki_tiers.py).
    from src.shared import coerce_bool

    d = SchedulerSettings()
    raw = _read_raw_strict() if strict else _read_raw()  # strict: a save that rewrites what it read
    if raw is None:
        return d
    _disclose_retired(raw)
    rate_mode = raw.get("collect_rate_mode", d.collect_rate_mode)
    if rate_mode not in VALID_RATE_MODES:
        rate_mode = d.collect_rate_mode
    settings = SchedulerSettings(
        autostart=coerce_bool(raw.get("autostart"), d.autostart),
        interval_minutes=_coerce_int(
            raw.get("interval_minutes"), d.interval_minutes, _MIN_INTERVAL, _MAX_INTERVAL
        ),
        continuous=coerce_bool(raw.get("continuous"), d.continuous),
        collect_rate_mode=rate_mode,
        collect_target_kbps=_coerce_int(
            raw.get("collect_target_kbps"), d.collect_target_kbps, _MIN_TARGET_KBPS, _MAX_TARGET_KBPS
        ),
        collect_parallelism=_coerce_int(
            raw.get("collect_parallelism"), d.collect_parallelism, 1, _MAX_PARALLELISM
        ),
        # lo=0 allows the unbounded default; hi is a generous safety ceiling for
        # an explicit soft cap, never a selection imposed by us.
        max_sources_per_run=_coerce_int(
            raw.get("max_sources_per_run"), d.max_sources_per_run, 0, 1_000_000
        ),
        crawl_max_depth=_coerce_int(raw.get("crawl_max_depth"), d.crawl_max_depth, 0, 6),
        crawl_max_pages=_coerce_int(raw.get("crawl_max_pages"), d.crawl_max_pages, 1, 500),
        select_languages=_coerce_list(raw.get("select_languages")),
        select_tags=_coerce_list(raw.get("select_tags")),
        select_source_types=_coerce_list(raw.get("select_source_types")),
        export_dir=str(raw.get("export_dir") or "").strip(),
        discovery_per_run=_coerce_int(raw.get("discovery_per_run"), d.discovery_per_run, 0, 100),
        world_discovery_per_pass=_coerce_int(
            raw.get("world_discovery_per_pass"), d.world_discovery_per_pass, 0, 12
        ),
        world_discovery_backlog_bound=_coerce_int(
            raw.get("world_discovery_backlog_bound"), d.world_discovery_backlog_bound, 0, 1_000_000
        ),
        world_discovery_country_backlog_bound=_coerce_int(
            raw.get("world_discovery_country_backlog_bound"), d.world_discovery_country_backlog_bound, 0, 1_000_000
        ),
        qualification_per_pass=_coerce_int(
            raw.get("qualification_per_pass"), d.qualification_per_pass, 0, 100
        ),
        qualification_recheck_per_pass=_coerce_int(
            raw.get("qualification_recheck_per_pass"), d.qualification_recheck_per_pass, 0, 100
        ),
        qualification_budget_auto=coerce_bool(
            raw.get("qualification_budget_auto"), d.qualification_budget_auto
        ),
        scrape_app_provided_only=coerce_bool(
            raw.get("scrape_app_provided_only"), d.scrape_app_provided_only
        ),
        language_equilibrium=_coerce_target(raw.get("language_equilibrium")),
        equilibrium_floor=_coerce_float(raw.get("equilibrium_floor"), d.equilibrium_floor, 0.0, 1.0),
        # Reuses _coerce_target: a {iso2: weight} map cleaned to {lowercased-key: float>0},
        # exactly the shape the priority ladder needs (empty = OFF).
        country_priority=_coerce_target(raw.get("country_priority")),
        auto_track_signals=coerce_bool(raw.get("auto_track_signals"), d.auto_track_signals),
        auto_import_calendars=coerce_bool(raw.get("auto_import_calendars"), d.auto_import_calendars),
        auto_track_law=coerce_bool(raw.get("auto_track_law"), d.auto_track_law),
        wiki_lane_state=_coerce_wiki_lane_state(raw.get("wiki_lane_state"), d.wiki_lane_state),
        wiki_lane_editions=_coerce_wiki_lane_editions(
            raw.get("wiki_lane_editions"), d.wiki_lane_editions
        ),
        wiki_lane_budget_gb=_coerce_int(
            raw.get("wiki_lane_budget_gb"),
            d.wiki_lane_budget_gb,
            WIKI_LANE_BUDGET_GB_MIN,
            WIKI_LANE_BUDGET_GB_MAX,
        ),
        wiki_lane_wizard_done=coerce_bool(
            raw.get("wiki_lane_wizard_done"), d.wiki_lane_wizard_done
        ),
        wiki_walk_enabled=coerce_bool(raw.get("wiki_walk_enabled"), d.wiki_walk_enabled),
        wiki_warm_enabled=coerce_bool(raw.get("wiki_warm_enabled"), d.wiki_warm_enabled),
        country_data_per_pass=_coerce_int(
            raw.get("country_data_per_pass"), d.country_data_per_pass, 0, 100
        ),
        crawl_supplement=coerce_bool(raw.get("crawl_supplement"), d.crawl_supplement),
        crawl_per_pass=_coerce_int(raw.get("crawl_per_pass"), d.crawl_per_pass, 0, 100),
        archive_backfill_per_pass=_coerce_int(
            raw.get("archive_backfill_per_pass"), d.archive_backfill_per_pass, 0, 100
        ),
        auto_run_market_rules=coerce_bool(
            raw.get("auto_run_market_rules"), d.auto_run_market_rules
        ),
        auto_refresh_stat_subscriptions=coerce_bool(
            raw.get("auto_refresh_stat_subscriptions"), d.auto_refresh_stat_subscriptions
        ),
        retired_mode=_coerce_retired_mode(raw.get("retired_mode")),
        repair_notice=_coerce_repair_notice(raw.get("repair_notice")),
    )
    _migrate_retired_mode(raw, settings)
    settings.wiki_lane_budget_gb = _follow_budget_default(raw, settings)
    return settings


def _follow_budget_default(raw: dict, settings: SchedulerSettings) -> int:
    """The lane budget to use: the stored one, unless it is only an OLD DEFAULT nobody chose.

    ``R53`` moved the published default from 20 to 150 GB. A settings file written before that
    holds ``20`` whether or not anyone picked it, because a save writes every field, so the
    code default alone would never reach an existing install. The follow is deliberately
    narrow, on both counts:

    * only a budget EQUAL to the default that was in force when the file was written
      (``wiki_lane_default_seen``; a file without the marker predates it, and its default was
      20) moves to the new one -- a number the operator set, 20 included, stays theirs, since
      the marker is rewritten with every save;
    * and only where the operator has NOT been through the wizard. Someone who read the
      disclosures and kept 20 GB consented to that number, and raising the cap on their disk
      without their word is the change this app does not make silently.
    """
    stored = settings.wiki_lane_budget_gb
    if settings.wiki_lane_wizard_done:
        return stored
    seen = _coerce_int(
        raw.get("wiki_lane_default_seen"),
        WIKI_LANE_LEGACY_DEFAULT_BUDGET_GB,
        WIKI_LANE_BUDGET_GB_MIN,
        WIKI_LANE_BUDGET_GB_MAX,
    )
    if stored == seen and seen != WIKI_LANE_DEFAULT_BUDGET_GB:
        return WIKI_LANE_DEFAULT_BUDGET_GB
    return stored


def _coerce_retired_mode(value) -> str:
    """Only a mode the disclosure table knows survives a load; anything else reads as none."""
    return value if isinstance(value, str) and value in _RETIRED_MODE_SENTENCES else ""


# Fields that are bookkeeping rather than a choice: a repair resetting them is nothing the
# operator has to check, so the notice does not count them.
_REPAIR_NOTICE_UNCOUNTED = frozenset(
    {"repair_notice", "retired_mode", "wiki_lane_default_seen", "wiki_lane_wizard_done"}
)


def _coerce_repair_notice(value) -> dict:
    """A stored repair notice, or ``{}``. Only setting names this module knows survive, so
    a damaged or hand-edited value can never make the panel name something that was not reset."""
    if not isinstance(value, dict):
        return {}
    known = {f.name for f in fields(SchedulerSettings)} - _REPAIR_NOTICE_UNCOUNTED

    def names(v) -> list[str]:
        return sorted({x for x in v if isinstance(x, str) and x in known}) if isinstance(v, list) else []

    reset, written_off = names(value.get("reset")), names(value.get("written_off"))
    if not reset and not written_off:
        return {}
    at = value.get("at")
    return {"at": at if isinstance(at, str) else "", "reset": reset, "written_off": written_off}


def _repair_notice(reset: list[str], written_off: list[str]) -> dict:
    """The notice a repair leaves behind: what went back to its default, and what was written OFF.

    A written-off field is named once, under ``written_off``: "reset" reads as "back to the
    default", and for those switches the default is ON."""
    from datetime import UTC, datetime

    return _coerce_repair_notice(
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "reset": [r for r in reset if r not in written_off],
            "written_off": written_off,
        }
    )


def save_settings(updates: dict, *, replace_damaged: bool = False) -> SchedulerSettings:
    """Apply a partial update and persist atomically. Validates before writing."""
    # Function-local: this module takes no module-level src import (tests/test_wiki_tiers.py).
    from src.shared import coerce_bool

    # A RETIRED key is REFUSED BY NAME, never accepted and dropped. Pydantic would drop an
    # undeclared field silently and this endpoint would answer 200 having changed nothing,
    # which tells a caller their scope decision took effect when it did not (the
    # 2026-09-16 `auto_track_signals` lesson). The refusal carries the ruling, so a caller
    # learns why rather than only that.
    for key in _RETIRED_KEYS:
        if key in updates and updates[key] is not None:
            raise SchedulerSettingsError(
                f"{key} has been retired and can no longer be set. {_RETIRED_KEYS[key]}"
            )
    reset: list[str] = []
    # The lane state BEFORE this save, so a change of it can be recorded with its time
    # (field test 2026-11-14 row 73). ``None`` when the stored value could not be read.
    wiki_state_before: str | None = None
    try:
        current = load_settings(strict=True)  # an unreadable store refuses; it does not save the defaults over it
        wiki_state_before = current.wiki_lane_state
    except _DamagedSchedulerSettingsError:
        if not replace_damaged:
            raise
        # The value is there and cannot be parsed, and this is the user's own save (the route says so): it replaces it, over the
        # defaults. Nothing readable is lost; what this save does not supply is reported as reset. One uncached read first, so a
        # value another process repaired in the meantime is kept, not overwritten.
        from src.config.kv_store import kv_invalidate

        kv_invalidate(_KV_KEY)
        try:
            current = load_settings(strict=True)
            # Repaired in the meantime: the stored state is readable again, so a change of
            # it is measured against that and not recorded as a replacement.
            wiki_state_before = current.wiki_lane_state
        except _DamagedSchedulerSettingsError:
            current = SchedulerSettings()
            reset = sorted(set(current.to_dict()) - {k for k, v in updates.items() if v is not None})
            # A replacement never starts network work the user's save did not ask for: what it does not supply is written OFF.
            written_off: list[str] = []
            for off in _ONLINE_OFF_ON_REPLACE:
                if updates.get(off) is None:
                    setattr(current, off, False)
                    written_off.append(off)
            if updates.get("wiki_lane_state") is None:
                # ROW 92 (field test 2026-11-14): this wrote ``halted`` every time, silently.
                # A recorded HALTED or STOPPED lane now keeps that state, and its record (with
                # its start) is left as it is. A lane last known RUNNING is still paused, on
                # purpose, and that pause is recorded as the repair's: the replacement starts
                # from the defaults, so the lane's editions (all twelve) and its storage budget
                # (150 GB) are back at values the operator may have narrowed, and running on
                # them would widen what they chose without their word. Running is never taken
                # from a record either, because a record can be stale (a backup restore writes
                # no record), and a stale record must fail toward LESS network work.
                known = _last_known_wiki_lane_state()
                was_running = known == "running"
                if known in ("halted", "stopped"):
                    current.wiki_lane_state = str(known)
                    wiki_state_before = known
                else:
                    current.wiki_lane_state = "halted"
                    written_off.append("wiki_lane_state")
                reset = [r for r in reset if r != "wiki_lane_state"]
            else:
                was_running = False
            current.written_off_fields = written_off  # type: ignore[attr-defined]
            # Shown once, visibly, until dismissed (row 94): the log line below is for an
            # operator who reads logs, and most do not.
            current.repair_notice = _repair_notice(reset, written_off)
            # LOUD, because nothing on screen says it yet: the reset list reaches the route's
            # answer, and an operator reading the log is told what stopped and why.
            _LOG.warning(
                "the stored scheduler settings were unreadable and were replaced by a save; "
                "these switches were written OFF so a repair starts no network work: %s; "
                "the Wikipedia lane is %s (%s)",
                ", ".join(written_off) or "none",
                current.wiki_lane_state,
                (
                    "as it was"
                    if "wiki_lane_state" not in written_off
                    else "paused by the repair: it was running, and its editions and storage budget were reset to "
                    "the defaults, so check them before resuming it"
                    if was_running
                    else "paused by the repair: its last state was not recorded"
                ),
            )
    current.reset_fields = reset  # type: ignore[attr-defined]

    # ``mode`` is REFUSED BY NAME, like the retired keys above and for the same reason: a
    # caller still sending it would otherwise get a 200 that changed nothing.
    if "mode" in updates and updates["mode"] is not None:
        raise SchedulerSettingsError(
            "mode has been retired and can no longer be set (ruling Q1020, 2026-09-15). "
            "Feed collection runs on every pass and every other kind runs beside it as a "
            "lane; switch a lane with its own setting instead."
        )
    if "retired_mode" in updates and updates["retired_mode"] is not None:
        # The one value an operator may write is "" -- the Dismiss button. Anything else
        # would let a caller manufacture a disclosure for a migration that never ran.
        if str(updates["retired_mode"]) != "":
            raise SchedulerSettingsError(
                "retired_mode can only be cleared (set to an empty string)"
            )
        current.retired_mode = ""
    if "repair_notice" in updates and updates["repair_notice"] is not None:
        # Dismiss only, for the same reason as ``retired_mode``: a caller must not be able
        # to write a notice for a repair that never ran. The dismiss names the notice it was
        # shown (its ``at``) and clears only that one: a Dismiss clicked on a stale panel, or
        # on the very save that found the store unreadable again, must not clear a NEWER
        # notice nobody has read yet. A mismatch is not an error: the answer carries the
        # newer notice, so the panel draws it.
        ask = updates["repair_notice"]
        if not isinstance(ask, dict) or set(ask) != {"at"} or not isinstance(ask["at"], str):
            raise SchedulerSettingsError(
                "repair_notice can only be dismissed, as {\"at\": <the notice's at>}"
            )
        if not reset and current.repair_notice.get("at") == ask["at"]:
            current.repair_notice = {}
    for key in (
        "auto_run_market_rules",
        "auto_refresh_stat_subscriptions",
        "auto_import_calendars",
        "auto_track_law",
    ):
        if key in updates and updates[key] is not None:
            setattr(current, key, coerce_bool(updates[key], getattr(current, key)))
    if "autostart" in updates and updates["autostart"] is not None:
        current.autostart = coerce_bool(updates["autostart"], current.autostart)
    if "continuous" in updates and updates["continuous"] is not None:
        current.continuous = coerce_bool(updates["continuous"], current.continuous)
    if "auto_track_signals" in updates and updates["auto_track_signals"] is not None:
        current.auto_track_signals = coerce_bool(
            updates["auto_track_signals"], current.auto_track_signals
        )
    if "wiki_lane_state" in updates and updates["wiki_lane_state"] is not None:
        # REFUSES an unknown state rather than coercing it. A lane whose state fell
        # back to a default on a typo would be running when the operator asked it to
        # stop, which is the one direction this control must never fail in.
        current.wiki_lane_state = _require_wiki_lane_state(updates["wiki_lane_state"])
    if "wiki_lane_editions" in updates and updates["wiki_lane_editions"] is not None:
        current.wiki_lane_editions = _require_wiki_lane_editions(updates["wiki_lane_editions"])
    if "wiki_lane_budget_gb" in updates and updates["wiki_lane_budget_gb"] is not None:
        current.wiki_lane_budget_gb = _require_wiki_lane_budget_gb(updates["wiki_lane_budget_gb"])
    if "wiki_lane_wizard_done" in updates and updates["wiki_lane_wizard_done"] is not None:
        current.wiki_lane_wizard_done = coerce_bool(
            updates["wiki_lane_wizard_done"], current.wiki_lane_wizard_done
        )
    if "wiki_walk_enabled" in updates and updates["wiki_walk_enabled"] is not None:
        current.wiki_walk_enabled = coerce_bool(
            updates["wiki_walk_enabled"], current.wiki_walk_enabled
        )
    if "wiki_warm_enabled" in updates and updates["wiki_warm_enabled"] is not None:
        current.wiki_warm_enabled = coerce_bool(
            updates["wiki_warm_enabled"], current.wiki_warm_enabled
        )
    if "crawl_supplement" in updates and updates["crawl_supplement"] is not None:
        current.crawl_supplement = coerce_bool(
            updates["crawl_supplement"], current.crawl_supplement
        )
    if "qualification_budget_auto" in updates and updates["qualification_budget_auto"] is not None:
        current.qualification_budget_auto = coerce_bool(
            updates["qualification_budget_auto"], current.qualification_budget_auto
        )
    if "scrape_app_provided_only" in updates and updates["scrape_app_provided_only"] is not None:
        current.scrape_app_provided_only = coerce_bool(
            updates["scrape_app_provided_only"], current.scrape_app_provided_only
        )
    if "collect_rate_mode" in updates and updates["collect_rate_mode"] is not None:
        rm = str(updates["collect_rate_mode"])
        if rm not in VALID_RATE_MODES:
            raise SchedulerSettingsError(
                f"collect_rate_mode must be one of: {', '.join(VALID_RATE_MODES)}"
            )
        current.collect_rate_mode = rm

    def _ranged(key: str, lo: int, hi: int, label: str) -> None:
        if key in updates and updates[key] is not None:
            raw_v = updates[key]
            if isinstance(raw_v, float) and not math.isfinite(raw_v):
                # row 252: int(inf) raised OverflowError past this refusal (a 500, not a 400); NaN too
                raise SchedulerSettingsError(f"{label} must be an integer")
            try:
                v = int(raw_v)
            except (TypeError, ValueError, OverflowError):
                raise SchedulerSettingsError(f"{label} must be an integer") from None
            if not (lo <= v <= hi):
                raise SchedulerSettingsError(f"{label} must be between {lo} and {hi}")
            setattr(current, key, v)

    if "export_dir" in updates and updates["export_dir"] is not None:
        current.export_dir = str(updates["export_dir"]).strip()

    _ranged("discovery_per_run", 0, 100, "discovery_per_run")
    _ranged("world_discovery_per_pass", 0, 12, "world_discovery_per_pass")
    _ranged("world_discovery_backlog_bound", 0, 1_000_000, "world_discovery_backlog_bound")
    _ranged("world_discovery_country_backlog_bound", 0, 1_000_000, "world_discovery_country_backlog_bound")
    _ranged("qualification_per_pass", 0, 100, "qualification_per_pass")
    _ranged("qualification_recheck_per_pass", 0, 100, "qualification_recheck_per_pass")
    _ranged("country_data_per_pass", 0, 100, "country_data_per_pass")
    _ranged("crawl_per_pass", 0, 100, "crawl_per_pass")
    _ranged("archive_backfill_per_pass", 0, 100, "archive_backfill_per_pass")
    _ranged("collect_parallelism", 1, _MAX_PARALLELISM, "collect_parallelism")
    _ranged("collect_target_kbps", _MIN_TARGET_KBPS, _MAX_TARGET_KBPS, "collect_target_kbps")
    _ranged("interval_minutes", _MIN_INTERVAL, _MAX_INTERVAL, "interval_minutes")
    # Audit finding 2026-07-17: this was `1, 1000` -- but max_sources_per_run is
    # documented + tested (tests/test_no_source_cap.py) as "0 = UNBOUNDED (cover
    # every source) -- the default. Any cap silently SELECTS which sources to
    # skip, which cannot be justified (maintainer 2026-06-13)", and load_settings
    # (above) already coerces it with bounds (0, 1_000_000). The stale 1..1000
    # range here meant a client could never explicitly PUT {"max_sources_per_
    # run": 0} to reset the cap to unbounded, and could never set a cap above
    # 1000 either -- a real regression relative to the maintainer's own ruling.
    _ranged("max_sources_per_run", 0, 1_000_000, "max_sources_per_run")
    _ranged("crawl_max_depth", 0, 6, "crawl_max_depth")
    _ranged("crawl_max_pages", 1, 500, "crawl_max_pages")

    for key in ("select_languages", "select_tags", "select_source_types"):
        if key in updates:
            setattr(current, key, _coerce_list(updates[key]))

    if "language_equilibrium" in updates:
        # A dict target (or None/empty to turn the lever OFF). Malformed entries
        # are dropped by _coerce_target; an all-invalid target becomes {} = OFF.
        val = updates["language_equilibrium"]
        if val is not None and not isinstance(val, dict):
            raise SchedulerSettingsError(
                "language_equilibrium must be an object of {language: weight}"
            )
        current.language_equilibrium = _coerce_target(val)
    if "equilibrium_floor" in updates and updates["equilibrium_floor"] is not None:
        try:
            f = float(updates["equilibrium_floor"])
        except (TypeError, ValueError, OverflowError):
            raise SchedulerSettingsError("equilibrium_floor must be a number") from None
        if not (0.0 <= f <= 1.0):
            raise SchedulerSettingsError("equilibrium_floor must be between 0 and 1")
        current.equilibrium_floor = f

    if "country_priority" in updates:
        # A {iso2: weight} map (or None/empty to turn the ladder OFF). Malformed entries
        # are dropped by _coerce_target; an all-invalid map becomes {} = OFF.
        val = updates["country_priority"]
        if val is not None and not isinstance(val, dict):
            raise SchedulerSettingsError(
                "country_priority must be an object of {country: weight}"
            )
        current.country_priority = _coerce_target(val)

    payload = {"version": SETTINGS_VERSION, **current.to_dict()}
    if not _use_kv():
        path = _settings_path()
        from src.safety.file_lock import (
            atomic_replace,  # inside the function: this module has no src imports at module level (tests/test_wiki_tiers.py)
        )

        # row 1063: one try; saves here take no file lock, so a retried older save could land after a newer one
        atomic_replace(path, json.dumps(payload, indent=2, sort_keys=True), fsync=False, replace_retry_s=0.0)
        return current
    from src.config.kv_store import kv_set_json

    kv_set_json(_KV_KEY, payload)
    if current.wiki_lane_state != wiki_state_before:
        from src.wiki.lane_state_record import note_change

        note_change(
            wiki_state_before,
            current.wiki_lane_state,
            by=(
                "settings-replacement"
                if wiki_state_before is None and updates.get("wiki_lane_state") is None
                else "settings-save"
            ),
        )
    return current
