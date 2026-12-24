"""
Offline OSM region download manager (Group M — offline mapping).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Manages resumable downloads of the bundled-catalog OSM region extracts
(``src.geo.osm_regions``) exactly like the Wikipedia dumps subsystem
(``src.wiki.dumps``): a persisted, operator-reorderable queue; up to
``max_concurrent`` downloads in PARALLEL (these write FILES, not the DB — no
single-writer contention); resume via HTTP Range; pause/resume/cancel. Every
fetch rides the GUARDED socket factory, so:

  * the network KILL SWITCH (airplane mode) refuses a download outright
    (degrade loudly — never a silent clearnet egress, UI invariant #14);
  * the protected-mode proxy (Tor) is honoured, and each download's URL is its
    stream-isolation token, so parallel downloads of DIFFERENT regions ride
    DIFFERENT Tor circuits (aggregate speedup instead of one shared circuit).

This is a SEPARATE, self-contained manager (the proven wiki one stays untouched):
an OSM region has ONE artifact (the ``.osm.pbf``), so the key is simply the region
code — there is no per-region "kind" dimension. No network happens at import or
boot (zero-network boot stands); a download only starts on an explicit, consented
operator action.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

from src.geo.osm_regions import estimate_bytes, get_region, is_valid_code
from src.ingest import download_retry
from src.ingest.download_rate import RateRegistry
from src.ingest.segmented_download import (
    choose_mirror,
    default_fetch_segment,
    default_mirror_probe,
    segmented_fetch,
)
from src.monitoring import secret_scrub
from src.monitoring.secret_scrub import UNREADABLE_TEXT, log_failure, record_text, scrubbed

_LOG = logging.getLogger(__name__)

_CHUNK = 1024 * 1024  # 1 MiB


def _clean_extra(value):
    """``value`` (read from a state file, so JSON: dicts, lists, strings, numbers) with every held passphrase taken out of every
    string in it AND out of every dict key; a key that holds one (or that cannot be checked) is dropped with its value, since a
    key cannot be rewritten to something else without becoming another key. The scrub never raises (``scrubbed`` returns the
    withheld marker for a text it cannot check); a value nested past what the interpreter can walk is raised to the caller."""
    if isinstance(value, str):
        return scrubbed(value)
    if isinstance(value, dict):
        return {k: _clean_extra(v) for k, v in value.items() if not isinstance(k, str) or scrubbed(k) == k}
    if isinstance(value, list):
        return [_clean_extra(v) for v in value]
    return value

# OSM extracts are large (continents are multi-GB, the planet ~72 GB), so the
# default parallelism is conservative; raise via OO_OSM_CONCURRENCY. Parallel
# downloads each ride their own Tor circuit (per-URL stream isolation), so the
# excess still QUEUES reorderably rather than over-launching. Per-host politeness
# (Geofabrik / the planet mirror) is enforced by the guarded session, never
# traded for speed.
_DEFAULT_OSM_CONCURRENCY = max(1, int(os.getenv("OO_OSM_CONCURRENCY", "2")))

# Mirrors used by the URL builder. Geofabrik serves the continent extracts; the
# whole-planet file is NOT a Geofabrik product, it lives on the OSM planet mirror.
GEOFABRIK_BASE = "https://download.geofabrik.de"
PLANET_URL = "https://planet.openstreetmap.org/pbf/planet-latest.osm.pbf"
#: The full-history planet (Q814 = b): the same host as the planet, another path.
HISTORY_URL = "https://planet.openstreetmap.org/pbf/full-history/history-latest.osm.pbf"


def osm_filename(code: str) -> str:
    """Local filename for a region's compressed extract."""
    return f"{(code or '').strip().lower()}-latest.osm.pbf"


def osm_download_url(code: str) -> str:
    """Mirror URL for a region code.

    ``is_valid_code`` is the path-safety gate (lowercase letters joined by single
    hyphens, ``^[a-z]+(-[a-z]+)*$``), so a code can never escape into a path/URL
    it shouldn't — Geofabrik country sub-paths (which contain ``/``) are rejected
    here by design (top-level extracts only at this slice).
    """
    c = (code or "").strip().lower()
    if not is_valid_code(c):
        raise ValueError(f"invalid OSM region code {code!r}")
    if c == "planet":
        return PLANET_URL
    if c == "planet-history":
        return HISTORY_URL
    return f"{GEOFABRIK_BASE}/{c}-latest.osm.pbf"


@dataclass
class OsmDownloadEntry:
    key: str  # the region code (one artifact per region)
    code: str
    name: str
    url: str
    dest: str
    total_bytes: int = 0
    downloaded_bytes: int = 0
    status: str = "queued"  # queued | downloading | paused | done | error
    error: str | None = None
    # WHO paused it, while it is paused: "airplane" (the kill switch -- this app's own
    # setting, named as such per invariant #14e's corollary), "operator" (the Pause
    # button) or "restart" (the process ended mid-download). Before S04-08's S5 all
    # three read as a bare "paused" with ``error=None``, so a download held by airplane
    # mode looked exactly like one the operator had stopped. ``to_dict`` reports it only
    # while the status is "paused", so a stale value never outlives the pause.
    paused_by: str | None = None
    # R768's queue ruling: why a QUEUED download is HELD instead of started -- "protected" (protected mode came on and it was
    # queued, or had started, over the direct connection), "unprotected" (R772: protected mode went off and it was queued, or
    # had started, through the proxy), "proxy" (R772: the proxy was changed) or "settings" (the settings could not be read,
    # R769) -- and the transport identity it was queued under (``transport_watch.transport_id``: "direct", "unknown" or
    # "protected:<digest>", never an address). A held download keeps its place and waits for the operator's
    # "Resume the queue", never for a mode change.
    held_by: str | None = None
    queued_mode: str | None = None
    # C11 (2026-07-24 throughput brief, S-C): operator/config-supplied acceleration
    # inputs — EMPTY for every real catalog entry today (no verified Geofabrik
    # mirror list or per-file checksum could be confirmed from this sandbox; see
    # src.ingest.segmented_download's module docstring). Dormant by construction:
    # blank fields fall straight through to the proven single-stream path below.
    mirrors: list[str] = field(default_factory=list)
    expected_sha256: str = ""
    # Row 821: the automatic retry of a TRANSIENT failure, as ``src.wiki.dumps.DownloadEntry`` (``src.ingest.download_retry``).
    attempts: int = 0
    retry_at: float | None = None
    # The most bytes any attempt had on disk: only growth past it counts as progress (a server that ignores Range and drops
    # at the same place never restarts the count).
    high_water: int = 0
    # The attempts this failure gets (``download_retry.attempt_limit``: fewer for a proxy failure); 0 = the default.
    attempt_cap: int = 0

    def __post_init__(self) -> None:
        # Not dataclass fields (``asdict`` skips them): the keys a NEWER build wrote beside the ones this build knows, kept so
        # that a rewrite by this build hands them back; and the stored error text this process could not check.
        self._extra: dict = {}
        self._unchecked_error: str | None = None

    def state_dict(self) -> dict:
        """What the state file holds for this entry: the fields this build declares, and every key a newer build added."""
        from src.safety.transport_watch import coarse

        return {**self._extra, **asdict(self), "queued_mode": coarse(self.queued_mode)}  # R772(b): never the keyed identity

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("queued_mode", None)  # R772(b): what the transport was is the server's business; the page gets held_by and a token
        if self._unchecked_error is not None and self.error == self._unchecked_error:
            # The words on disk were written by an earlier build and cannot be checked for a passphrase now: the page gets the
            # marker, the file keeps the words (they come back readable once what the process holds can be read again).
            d["error"] = UNREADABLE_TEXT
        d["paused_by"] = self.paused_by if self.status == "paused" else None
        d["held_by"] = self.held_by if self.status == "queued" else None
        d["retry_at"] = self.retry_at if self.status == "error" else None
        d["max_attempts"] = self.attempt_cap or download_retry.MAX_ATTEMPTS
        d["percent"] = (
            round(100.0 * self.downloaded_bytes / self.total_bytes, 1) if self.total_bytes else 0.0
        )
        # The catalog estimate (zero-network) so the UI can show an expected size
        # BEFORE the real Content-Length arrives — labelled an estimate, never
        # conflated with the measured total_bytes (which stays 0 until the fetch).
        d["size_estimate_bytes"] = estimate_bytes(self.code)
        return d


class OsmDownloadManager:
    """Resumable OSM region downloads with persisted, reorderable queue state."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        http_get=None,
        http_head=None,
        max_concurrent: int | None = None,
        mirror_probe=None,
        fetch_segment=None,
        segment_min_bytes: int | None = None,
        on_done: Callable[[str], object] | None = None,
        on_delete: Callable[[str], object] | None = None,
    ):
        from src.paths import data_dir

        self.base_dir = Path(base_dir) if base_dir else (data_dir() / "osm_regions")
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.base_dir / "downloads.json"
        self._http_get = http_get
        #: Told the region's key when a download finishes (row 1365: the countries a person asked to read after it).
        self._on_done = on_done
        self._on_delete = on_delete
        self._http_head = http_head
        # Row 821: the clock and the timer of the automatic retry, injected so a test drives the backoff without waiting it out.
        self._clock = time.time
        self._start_timer = _start_retry_timer
        # C11: injectable for tests; the real defaults route through the guarded
        # factory with per-segment/per-mirror isolation tokens (never used unless
        # an entry actually carries mirrors/expected_sha256 — see OsmDownloadEntry).
        self._mirror_probe = mirror_probe or default_mirror_probe
        self._fetch_segment = fetch_segment or default_fetch_segment
        self._segment_min_bytes = (
            segment_min_bytes if segment_min_bytes and segment_min_bytes > 0 else 1024 * 1024
        )
        self._entries: dict[str, OsmDownloadEntry] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._stops: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._seq = 0  # R768: launch order, so downloads stopped together re-queue in the order they ran
        self._save_lock = threading.Lock()
        # PERF-09: owner-measured bytes-over-time, one sampler per key. The
        # SAME registry the wiki-dump manager uses -- these two download loops
        # grew independently and have already had a fix land on one and not the
        # other (backup enumeration, resume); one shared measurement is what
        # stops that here. In-memory only, never in _save().
        self._rates = RateRegistry()  # state-file writes only (see _save)
        self.max_concurrent = (
            max_concurrent if max_concurrent and max_concurrent > 0 else _DEFAULT_OSM_CONCURRENCY
        )
        self._order: list[str] = []
        self._extra_state: dict = {}  # top-level keys a newer build wrote beside ``entries`` / ``queue_order``
        # True while a stored text was kept AS IT WAS because the held passphrases could not be read: the next save checks it again.
        self._unchecked_pending = False
        self._load()

    # -- state ------------------------------------------------------------- #

    def _load(self) -> None:
        parsed = False
        if self.state_path.exists():
            try:
                raw = json.loads(self.state_path.read_text("utf-8"))
                if isinstance(raw, dict) and "entries" in raw:
                    self._order = [k for k in raw.get("queue_order", []) if isinstance(k, str)]
                    self._extra_state = {k: v for k, v in raw.items() if k not in ("entries", "queue_order")}
                    raw = raw["entries"]
                for k, v in raw.items():
                    entry = OsmDownloadEntry(**{f: v[f] for f in OsmDownloadEntry.__annotations__ if f in v})
                    entry._extra = {f: val for f, val in v.items() if f not in OsmDownloadEntry.__annotations__}
                    self._entries[k] = entry
                parsed = True
            except Exception as exc:  # noqa: BLE001 - a bad state file must not crash startup
                log_failure(_LOG, "OSM downloads state unreadable; ignoring", exc, level=logging.WARNING)
        changed = self._scrub_stored()
        # No worker thread survives a process restart, so a persisted
        # "downloading" status is stale -- demote it to "paused" (the partial file
        # is kept and resumable) rather than leaving a phantom blocking a slot.
        for e in self._entries.values():
            # R772(b): the state file keeps only the KIND of transport. A download queued through a proxy (or by a build that
            # recorded none) cannot be confirmed in this process, so it shows HELD from the first read, named; no settings are
            # read here and nothing is fetched (zero-network boot stands). One queued while the settings could not be read too.
            if e.status == "queued" and e.held_by is None and e.queued_mode in (None, "protected"):
                e.held_by = "unverified"
            elif e.status == "queued" and e.held_by is None and e.queued_mode == "unknown":
                e.held_by = "settings"
        for e in self._entries.values():
            if e.status == "downloading":
                e.status = "paused"
                e.paused_by = "restart"
            elif e.status == "error" and e.retry_at is not None:
                # Row 821: the retry timer died with the process; nothing is fetched at boot. Shown as stopped by the restart.
                e.status = "paused"
                e.paused_by = "restart"
                e.error = None
                e.retry_at = None
        if changed and parsed:
            # Written back now, not at the next save: the file on disk is what an older text sits in. Only after a COMPLETE
            # read, so that a partly read file never replaces the one on disk with fewer entries.
            try:
                self._save()
            except Exception as save_exc:  # noqa: BLE001 - startup must not fail on its own bookkeeping
                log_failure(_LOG, "OSM downloads state could not be rewritten after a scrub", save_exc, level=logging.WARNING)

    def _scrub_stored(self, *, mark: bool = True) -> bool:
        """Take the passphrases this process holds out of every text the state file keeps beyond what this build writes fresh: each
        entry's ``error`` (an older build stored it unscrubbed) and the keys a newer build added (``_extra``, ``_extra_state``:
        values, nested values and key names). Returns whether anything changed.

        When what the process holds could not be read the texts cannot be checked AT ALL: they stay as they are (they were already
        in the file and go nowhere new; ``to_dict`` serves the marker for an error) and the next save checks them again. Only that
        case: a text that WAS checked and has to be withheld whole (it holds a secret under the floor, or none can be taken out
        cleanly) is written as the marker, so no readable passphrase stays in the file. An extra that cannot be walked is dropped.

        ``mark`` is True only at load, where the texts are the ones read from disk: a save that finds the holdings unreadable again
        must not mask an error stored since (the class-only text of a failed download is already clean)."""
        if secret_scrub.held_passphrases() is None:
            self._unchecked_pending = True
            if mark:
                for e in self._entries.values():
                    if e.error:
                        e._unchecked_error = e.error
            return False
        changed = False
        for e in self._entries.values():
            if e.error:
                clean = scrubbed(e.error)
                changed = changed or clean != e.error
                e.error = clean
            # The mask comes off AFTER the clean text is in: a reader (``list`` holds another lock than a save) that looks in
            # between would otherwise be served the words as they were.
            e._unchecked_error = None
            try:
                extra = _clean_extra(e._extra)
            except Exception:  # noqa: BLE001 - an extra that cannot be walked cannot be checked: dropped, never kept
                extra = {}
            changed = changed or extra != e._extra
            e._extra = extra
        try:
            top = _clean_extra(self._extra_state)
        except Exception:  # noqa: BLE001 - as above
            top = {}
        changed = changed or top != self._extra_state
        self._extra_state = top
        self._unchecked_pending = False
        return changed

    def _save(self) -> None:
        # Serialized under one lock so each written state file is internally
        # consistent (the worker thread and the API thread both write it).
        with self._save_lock:
            if self._unchecked_pending:
                self._scrub_stored(mark=False)  # what could not be read at load may be readable now
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        **self._extra_state,
                        "entries": {k: e.state_dict() for k, e in self._entries.items()},
                        "queue_order": list(self._order),
                    },
                    indent=2,
                ),
                "utf-8",
            )
            tmp.replace(self.state_path)

    def _downloading_now(self) -> int:
        # Count by STATUS, not thread liveness: a slot is claimed (status set under
        # the lock) the instant it is selected, so concurrent _pump/start calls can
        # never over-launch past max_concurrent.
        return sum(1 for e in self._entries.values() if e.status == "downloading")

    def _launch(self, entry: OsmDownloadEntry) -> None:
        stop = threading.Event()

        def _run() -> None:
            from src.safety import transport_watch as tw

            # R768: the whole download is ONE run, started on the transport the launch decision read; every session it builds
            # (probe, size read, segments, the body) checks that one watch, so a switch in between stops it rather than moving it.
            mode = getattr(entry, "_launch_mode", None)
            with tw.run(tw.for_launch(mode)) if mode else contextlib.nullcontext():
                self._download(entry, stop)
            self._pump()  # a finished/paused/errored slot frees the queue
            if entry.status == "done" and self._on_done is not None:
                try:
                    self._on_done(entry.key)
                except Exception as exc:  # noqa: BLE001 - the file is here whatever follows it
                    log_failure(_LOG, f"what follows the OSM download {entry.key} did not start", exc, level=logging.WARNING)

        t = threading.Thread(target=_run, name=f"oo-osm-{entry.key}", daemon=True)
        with self._lock:
            # Registered together and under the lock, so that the failed launch below can tell whether the registration it finds
            # is still its own: a second start() of the same key registers both in one step or not yet.
            self._stops[entry.key] = stop
            self._threads[entry.key] = t
        try:
            t.start()
        except Exception as exc:
            # R393. The slot was claimed ("downloading", saved) before this call and no worker will ever end it: left as it is,
            # the entry counts against ``max_concurrent`` until it is retried or deleted or the process restarts, the other
            # entries queue behind it, and a retry at capacity is itself queued with nothing to launch it. Only an Exception is
            # taken: an interrupt that lands while start() waits for the new thread leaves the OS thread created and about to
            # run the worker, and freeing the slot then would let a second start run a second worker for the same file. The
            # text is the class and nothing it said, as every neighbouring start says it.
            with self._lock:
                # Put back only what THIS launch registered. A second start() of the same key (it finds a thread that is not
                # alive and a status of "downloading") registers its own stop event and thread, together and under this lock,
                # and its worker is then the entry's: dropping its stop event would leave a live download that pause() cannot
                # reach. The stop event tells whose registration this is. ``_threads`` keeps the thread that never started:
                # ``is_alive()`` reads False for it, which is all start() asks of it.
                if self._stops.get(entry.key) is stop:
                    del self._stops[entry.key]
                    # A second start() that got in first may have queued the entry (capacity) or paused it (airplane mode):
                    # that status is its answer to its caller, and it is not ours to overwrite.
                    if entry.status == "downloading":
                        entry.status = "error"
                        entry.error = f"{type(exc).__name__}: could not start the worker thread"
                        try:
                            self._save()
                        except Exception as save_exc:  # noqa: BLE001 - the start's own error is the one to raise
                            log_failure(_LOG, f"OSM region download state for {entry.key} could not be saved", save_exc, level=logging.WARNING)
            raise

    def _pump(self) -> None:
        """Start QUEUED entries until ``max_concurrent`` are in flight, FIFO over
        the operator-reorderable queue. Each selected entry claims its slot (status
        -> "downloading") UNDER THE LOCK before launch, so two concurrent pumps can
        never exceed capacity; the launch itself runs outside the lock."""
        from src.ingest import kill_switch_active
        from src.safety.transport_watch import hold_reason, mode_now

        if download_retry.exiting():
            # Row 851: the app is stopping (the note the retry timers read, row 840). A download that ends now frees its slot
            # and pumps; nothing is started on a process that is going down. Every entry stays as it is, queued, as after any
            # stop: the next start reads it queued, and the operator's Resume or Download click starts it.
            return
        mode = mode_now()  # one reading of the transport identity for the whole queue, taken before the lock
        to_launch: list[OsmDownloadEntry] = []
        with self._lock:
            # R617: a worker that airplane mode paused frees its slot and pumps. Under airplane mode EVERY queued entry is
            # presented PAUSED (resumable), as start() presents one, and not only as many as there are free slots: going back
            # online starts nothing by itself, so an entry left "queued" behind them would have no worker ever to launch it.
            offline = kill_switch_active()
            claimed = False
            free = self.max_concurrent - self._downloading_now()
            for k in list(self._order):
                e = self._entries.get(k)
                if e is None or e.status != "queued":
                    self._order.remove(k)
                    continue
                if e.held_by is not None:
                    continue  # R768: held in its place until the operator resumes the queue; a mode change starts nothing
                if not offline:
                    reason = hold_reason(e.queued_mode, mode)
                    if reason is not None:
                        # Queued under the direct connection and protected mode is now on, or the settings cannot be read: HELD,
                        # never started over the protected transport without the operator's own click in that mode.
                        e.held_by = reason
                        claimed = True
                        continue
                    if free <= 0:
                        continue  # waits its turn; the rest are still read, so every one that must be held is shown held
                self._order.remove(k)
                if offline:
                    e.status = "paused"
                    e.error = None
                    e.paused_by = "airplane"
                else:
                    e.status = "downloading"  # claim the slot atomically
                    e._launch_mode = mode  # type: ignore[attr-defined]  # the transport identity this decision read
                    self._seq += 1
                    e._launch_seq = self._seq  # type: ignore[attr-defined]
                    to_launch.append(e)
                    free -= 1
                claimed = True
            if claimed:
                self._save()
        for entry in to_launch:
            try:
                self._launch(entry)
            except Exception as exc:  # noqa: BLE001 - one entry that cannot start must not strand the ones claimed after it
                # When the failure came from ``start()``, ``_launch`` has already said "error" on the entry and given its slot
                # back. One raised before it (the Event or the Thread could not be built) leaves the claim as it was, and this log
                # line is then the only trace. Raising from here would leave the entries claimed after this one with no thread.
                log_failure(_LOG, f"OSM region download for {entry.key} could not start a worker", exc, level=logging.WARNING)

    def reorder(self, keys: list[str]) -> list[str]:
        """Reorder the QUEUED downloads (the same prioritisation control as the
        wiki dump queue). Unknown/non-queued keys are ignored; queued keys missing
        from the request keep their relative order at the tail. Returns the order."""
        with self._lock:
            queued = [
                k for k in self._order
                if self._entries.get(k) and self._entries[k].status == "queued"
            ]
            wanted = [k for k in keys if k in queued]
            tail = [k for k in queued if k not in wanted]
            self._order = wanted + tail
            self._save()
            return list(self._order)

    def resume_held(self, mode: str | None = None, *, everything: bool = False) -> int:
        """R768's queue ruling: the operator's ONE click that resumes the whole queue, in order, under the transport now in force.

        Every queued entry is re-stamped with the mode of this click and its hold lifted; each then passes that mode's own rules as
        it starts (the protected transport, or a refusal by name). Under unreadable settings the pump holds them again, with that
        reason. Returns how many were held. ``everything`` is row 821's "Resume all", as ``DumpDownloadManager.resume_held``:
        paused and failed downloads go back in the queue too, ahead of the waiting ones, in the order they were added."""
        from src.ingest import kill_switch_active
        from src.safety.transport_watch import queue_mode

        qmode = queue_mode() if mode is None else mode
        held = 0
        offline = everything and kill_switch_active()
        with self._lock:
            if everything and not offline:
                back = [
                    k for k, e in self._entries.items()
                    if e.status in ("paused", "error") and k not in self._order
                ]
                for k in back:
                    stuck = self._entries[k]
                    stuck.status = "queued"
                    stuck.error = None
                    stuck.paused_by = None
                    stuck.retry_at = None
                    stuck.attempts = 0
                    held += 1
                self._order = back + [k for k in self._order if k not in back]
            for k in self._order:
                e = self._entries.get(k)
                if e is None or e.status != "queued":
                    continue
                if e.held_by is not None:
                    held += 1
                e.held_by = None
                e.queued_mode = qmode
                e._stopped_seq = None  # type: ignore[attr-defined]
            self._save()
        self._pump()
        return held

    def queue_order(self) -> list[str]:
        with self._lock:
            return [
                k for k in self._order
                if self._entries.get(k) and self._entries[k].status == "queued"
            ]

    def list(self) -> list[dict]:
        from src.safety.transport_watch import display_token, mode_now, resume_transport

        # Read before the lock, as the pump reads the mode, and only when something is held (a racy peek: a hold that lands
        # between the peek and the lock is drawn without the transport for one poll, and a resume without it is refused).
        held_now = any(
            (e.held_by is not None and e.status == "queued") or e.status in ("paused", "error")  # row 821: "Resume all" names it too
            for e in list(self._entries.values())
        )
        tid = mode_now() if held_now else None
        transport = (resume_transport(tid), display_token(tid)) if tid is not None else (None, None)
        with self._lock:
            order = [
                k for k in self._order
                if self._entries.get(k) and self._entries[k].status == "queued"
            ]
            out = []
            for e in self._entries.values():
                d = e.to_dict()
                # Queue position lets the Settings list render + reorder the queue,
                # the same prioritisation control the task manager already offers.
                d["queue_position"] = (order.index(e.key) + 1) if e.key in order else None
                # PERF-09: the measurement rides BESIDE the byte counts, and
                # says so when there is nothing to report rather than 0.
                d["rate"] = self._rates.snapshot(
                    e.key, total_bytes=e.total_bytes or None, done_bytes=e.downloaded_bytes
                )
                if d.get("retry_at") is not None:
                    d["retry_in_s"] = max(0, round(d["retry_at"] - self._clock()))
                if d.get("held_by") or e.status in ("paused", "error"):
                    # R772: the panel says, before the click, which transport a resume would use, and sends the token back
                    d["resume_transport"], d["resume_token"] = transport
                out.append(d)
            return out

    # -- size probe -------------------------------------------------------- #

    def probe_size(self, code: str) -> int | None:
        """Server-reported size in bytes (HEAD), or None. A NETWORK call through
        the guarded factory (kill switch / proxy honoured); the catalog estimate
        is the zero-network default shown without this."""
        return self._probe_url_size(osm_download_url(code))

    def size_reading(self, code: str) -> dict:
        """The mirror's exact size for ``code`` with a NAMED reason when it could not be read.

        One HEAD, through the guarded factory. ``reason`` is ``airplane`` (the kill switch
        refused it: nothing left this machine), ``unreachable`` (the request was made and
        failed) or ``no-content-length`` -- never a 0, because "not read" and "empty" are
        opposite facts (invariant #14e). ``free_bytes`` is the local disk's free space where
        the file would land: a local reading, beside the remote one, so the two can be compared
        before anything is fetched.
        """
        import shutil

        from src.safety.fetcher import NetworkBlocked

        url = osm_download_url(code)
        out: dict = {
            "code": (code or "").strip().lower(),
            "url": url,
            "size_bytes": None,
            "reason": None,
            "estimate_bytes": estimate_bytes(code),
            "free_bytes": None,
        }
        probe = self.base_dir
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        with contextlib.suppress(OSError):
            out["free_bytes"] = shutil.disk_usage(probe).free
        head = self._http_head or _default_head
        try:
            resp = head(url)
            cl = resp.headers.get("Content-Length")
        except NetworkBlocked:
            out["reason"] = "airplane"
            return out
        except Exception:  # noqa: BLE001 - a transport failure is not a size of 0
            out["reason"] = "unreachable"
            return out
        try:
            out["size_bytes"] = int(cl) if cl else None
        except (TypeError, ValueError):
            out["size_bytes"] = None
        if out["size_bytes"] is None:
            out["reason"] = "no-content-length"
        return out

    def _probe_url_size(self, url: str) -> int | None:
        head = self._http_head or _default_head
        try:
            resp = head(url)
            cl = resp.headers.get("Content-Length")
            return int(cl) if cl else None
        except Exception:  # noqa: BLE001 - size is best-effort
            return None

    # -- download ---------------------------------------------------------- #

    def _entry_for(
        self,
        code: str,
        name: str | None = None,
        *,
        mirrors: Sequence[str] | None = None,
        expected_sha256: str = "",
    ) -> OsmDownloadEntry:
        key = (code or "").strip().lower()
        e = self._entries.get(key)
        if e is None:
            region = get_region(key)
            dest = self.base_dir / osm_filename(key)
            e = OsmDownloadEntry(
                key=key,
                code=key,
                name=name or (region.name if region else key),
                url=osm_download_url(key),  # raises on a path-unsafe code
                dest=str(dest),
                mirrors=list(mirrors or []),
                expected_sha256=expected_sha256,
            )
            self._entries[key] = e
            self._save()
        return e

    def _download_segmented(self, entry: OsmDownloadEntry, fetch_url: str, dest: Path) -> bool:
        """C11: attempt a segmented multi-circuit fetch. Returns True when it
        engaged and the file is written + entry updated; False when it declines
        (no size known, too large, or too small to split — the caller falls back
        to the proven sequential path). RAISES when it engaged but
        ``reassemble``'s integrity check failed — a corrupt/short segment must
        surface as a genuine download error, never a silently-downgraded
        fallback that could mask a tampered fetch."""
        total = self._probe_url_size(fetch_url) or entry.total_bytes
        if not total:
            return False
        data = segmented_fetch(
            fetch_url,
            total_bytes=total,
            expected_sha256=entry.expected_sha256,
            fetch_segment=self._fetch_segment,
            min_seg=self._segment_min_bytes,
        )
        if data is None:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Atomic (audit P15): through the one owner of atomic writes (a unique temp beside the name, flushed, moved over it, the temp removed on
        # a failure), so a crash mid-write leaves no file at the name a later start would resume from, and no half extract under its real name.
        from src.safety.file_lock import atomic_replace

        atomic_replace(dest, data)
        entry.total_bytes = len(data)
        entry.downloaded_bytes = len(data)
        entry.status = "done"
        entry.error = None
        self._save()
        return True

    def _download(
        self, entry: OsmDownloadEntry, stop_event: threading.Event | None = None
    ) -> OsmDownloadEntry:
        """Run the (resumable) download loop. Synchronous; used by start() in a thread."""
        from src.ingest import kill_switch_engaged_since, kill_switch_epoch
        from src.safety.fetcher import NetworkBlocked

        # This attempt's window (R614), opened before its first request (a mirror probe, a size read, the GET); once the transfer
        # runs, each chunk opens its own (below).
        epoch = kill_switch_epoch()
        http_get = self._http_get or _default_get
        dest = Path(entry.dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        resume = dest.stat().st_size if dest.exists() else 0

        # C11 (2026-07-24 throughput brief, S-C): pick the fastest REACHABLE
        # mirror for THIS attempt — a no-op (fetch_url stays entry.url) when
        # entry.mirrors is empty, which is every real catalog entry today (see
        # src.ingest.segmented_download's module docstring).
        fetch_url = entry.url
        if entry.mirrors:
            try:
                fetch_url = choose_mirror(entry.url, entry.mirrors, probe=self._mirror_probe)
            except Exception:  # noqa: BLE001 - mirror selection is best-effort
                fetch_url = entry.url

        failure: Exception | None = None
        stopped = False
        retry_at: float | None = None
        try:
            # A segmented multi-circuit fetch ONLY on a fresh start (no partial
            # file — segmented+resume semantics are out of scope) with a
            # verified whole-file checksum configured (dormant by default).
            if (
                resume == 0
                and entry.expected_sha256
                and self._download_segmented(entry, fetch_url, dest)
            ):
                entry.attempts = 0
                entry.retry_at = None
                return entry

            headers = {"Range": f"bytes={resume}-"} if resume else {}
            resp = http_get(fetch_url, headers)
            if download_retry.range_already_complete(getattr(resp, "status_code", 0), resp.headers, resume):
                # Row 821: the partial file is already the whole file (stopped after its last chunk): done, nothing fetched.
                entry.total_bytes = entry.downloaded_bytes = resume
                entry.status = "done"
                entry.error = None
                entry.attempts = 0
                entry.retry_at = None
                self._save()
                return entry
            resp.raise_for_status()
            status_code = getattr(resp, "status_code", 200)
            cl = int(resp.headers.get("Content-Length", 0) or 0)
            if status_code == 206:  # partial -> append
                mode, entry.total_bytes = "ab", resume + cl
            else:  # full -> restart
                # Row 821: the size THIS answer announces (0 when it announces none: then no short-body check), never a
                # total left from an earlier answer for what may be another file.
                resume, mode, entry.total_bytes = 0, "wb", cl
            entry.downloaded_bytes = resume
            entry.status = "downloading"
            entry.error = None
            self._save()
            # PERF-09: the measurement window starts HERE, which is also the
            # resume point -- a download that sat paused is never charged for
            # the time it spent stopped.
            rate = self._rates.start(entry.key, resume)
            from src.ingest import kill_switch_active

            with open(dest, mode) as fh:
                for chunk in resp.iter_content(_CHUNK):
                    # The transfer's window narrows to one chunk (R617, R614): the socket guard refuses new connects and never cuts
                    # an open stream, so a failure after the check below passed is the transfer's own unless a Stop touched the
                    # read since. Taken BEFORE the check, so a Stop landing between the two is in it.
                    epoch = kill_switch_epoch()
                    # Pause (resumable) on Pause OR when airplane mode engages MID-DOWNLOAD
                    # — the kill switch must halt an open file download, not only refuse new
                    # fetches (field test 2026-06-19 #36). Resume continues via HTTP Range.
                    if (stop_event is not None and stop_event.is_set()) or kill_switch_active():
                        entry.status = "paused"
                        entry.error = None
                        entry.paused_by = (
                            "operator" if (stop_event is not None and stop_event.is_set()) else "airplane"
                        )
                        self._save()
                        return entry
                    if not chunk:
                        continue
                    fh.write(chunk)
                    entry.downloaded_bytes += len(chunk)
                    # PERF-09: measured where the bytes actually land.
                    rate.observe(entry.downloaded_bytes)
            if entry.total_bytes and entry.downloaded_bytes < entry.total_bytes:
                # Row 821: the body ended before its announced length: never "done"; transient, continued by Range.
                raise download_retry.IncompleteDownload("the body ended before its announced length")
            entry.status = "done"
            entry.attempts = 0
            entry.retry_at = None
            self._save()
        except Exception as exc:  # noqa: BLE001 - record, never crash the worker thread
            from src.safety.transport_watch import TransportStopped

            if isinstance(exc, TransportStopped):
                # R768/R769: the session's watch stopped it (protected mode switched on under a direct download, or the settings
                # no longer readable). HELD at the head of the queue with that reason and the partial file kept: it never goes on,
                # on that transport or another, until the operator resumes the queue under the rules then in force.
                entry.status = "queued"
                entry.error = None
                entry.paused_by = None
                from src.safety.transport_watch import held_by_for, stop_reason_of

                entry.held_by = held_by_for(stop_reason_of(exc))
                mine = getattr(entry, "_launch_seq", 0) or 0
                entry._stopped_seq = mine  # type: ignore[attr-defined]
                with self._lock:
                    if entry.key in self._order:
                        self._order.remove(entry.key)
                    # At the head, after the downloads that were stopped with it and had started before it: the queue keeps the
                    # order they were running in, ahead of the ones that were waiting.
                    at = 0
                    while at < len(self._order):
                        other = self._entries.get(self._order[at])
                        seq = getattr(other, "_stopped_seq", None) if other is not None else None
                        if seq is None or seq > mine:
                            break
                        at += 1
                    self._order.insert(at, entry.key)
                stopped = True
            elif stop_event is not None and stop_event.is_set():
                # Row 821: the operator pressed Pause (or Cancel / Delete) while the request or a read was blocked, and the
                # failure that ended it arrived after the click. The click wins, as in the chunk loop above: PAUSED by the
                # operator, never "error", never an automatic retry (a retry would fetch again against the click).
                entry.status = "paused"
                entry.error = None
                entry.paused_by = "operator"
                entry.retry_at = None
                stopped = True
            elif isinstance(exc, NetworkBlocked) or kill_switch_engaged_since(epoch):
                # R617 (R320, R614): the Stop refused or cut this attempt, still engaged or cleared again before the failure
                # arrived. ``NetworkBlocked`` is raised only by the switch, so it also covers a Stop that landed after start()'s
                # check and before this worker opened its window. Stored as "error" the entry would wait for the operator; it is
                # presented as the chunk loop presents a Stop, PAUSED by airplane mode, resumable from the partial file. The cost:
                # a genuine failure sharing its window (the connect phase, or one chunk) with a Stop reads as paused, and Resume
                # asks again.
                entry.status = "paused"
                entry.error = None
                entry.paused_by = "airplane"
                stopped = True
            else:
                entry.status = "error"
                # The text the page shows is the engine's own words, minus any passphrase this process holds (a UnicodeError
                # is written by class alone: its message names a letter and an offset).
                entry.error = record_text(exc)
                failure = exc
                retry_at = self._plan_retry(entry, exc, stop_event)
        if failure is not None or stopped:
            # Saved and logged AFTER the handler: a save that fails (a full disk is the likely reason a download just failed) then
            # raises with no exception to chain, and the thread's excepthook would otherwise print the original one, unscrubbed.
            try:
                self._save()
            except Exception as save_exc:  # noqa: BLE001 - the worker thread must not die on its own bookkeeping
                log_failure(_LOG, f"OSM region download state for {entry.key} could not be saved", save_exc, level=logging.WARNING)
        if failure is not None:
            log_failure(_LOG, f"OSM region download failed for {entry.key}", failure, level=logging.WARNING)
            if retry_at is not None:
                # Row 840: the timer is a daemon thread no stop joins; fired after a shutdown was noted, it does nothing.
                due = download_retry.unless_shutdown(self._retry_due)
                self._start_timer(max(0.0, retry_at - self._clock()), due, entry.key, retry_at)
        return entry

    def _plan_retry(self, entry: OsmDownloadEntry, exc: BaseException, stop_event: threading.Event | None = None) -> float | None:
        """Row 821: when ``exc`` is transient and the attempts are not used up, the time the next attempt is due (set on the
        entry); otherwise None, and the entry stays failed with its reason until the user resumes it. Only NET growth past the
        most bytes any attempt had (``high_water``) starts a fresh run of attempts. A Pause that landed after the handler read
        the stop event wins here: paused by the operator, no retry."""
        if stop_event is not None and stop_event.is_set():
            entry.status, entry.error, entry.paused_by, entry.retry_at = "paused", None, "operator", None
            return None
        if entry.downloaded_bytes > entry.high_water:
            entry.high_water = entry.downloaded_bytes
            entry.attempts = 0  # it got further than ever: a fresh run of attempts
        entry.retry_at = None
        entry.attempt_cap = download_retry.attempt_limit(download_retry.download_failure_label(exc))
        if not download_retry.is_transient(exc) or entry.attempts >= entry.attempt_cap:
            return None
        entry.attempts += 1
        entry.retry_at = self._clock() + download_retry.backoff_delay(entry.attempts, download_retry.retry_after_s(exc))
        return entry.retry_at

    def _retry_due(self, key: str, at: float) -> bool:
        """Row 821, as ``DumpDownloadManager._retry_due``: back to the head of the queue under the transport it was approved
        under; the pump then pauses it (airplane mode), holds it (another transport, R768/R772) or starts it in its turn."""
        with self._lock:
            e = self._entries.get(key)
            if e is None or e.status != "error" or e.retry_at != at:
                return False
            stop = self._stops.get(key)
            if stop is not None and stop.is_set():
                # The last run's Pause was set after its retry was planned: the click wins, nothing is fetched.
                e.status, e.error, e.paused_by, e.retry_at = "paused", None, "operator", None
                self._save()
                return False
            e.status = "queued"
            e.retry_at = None
            e.held_by = None
            if key in self._order:
                self._order.remove(key)
            self._order.insert(0, key)
            self._save()
        self._pump()
        return True

    def start(
        self,
        code: str,
        name: str | None = None,
        *,
        mirrors: Sequence[str] | None = None,
        expected_sha256: str = "",
    ) -> dict:
        """Begin or resume a region download in a background thread.

        Raises ``ValueError`` for a path-unsafe code (via the URL builder). When
        capacity is full the entry QUEUES (reorderable) instead of over-launching.
        ``mirrors``/``expected_sha256`` (C11, keyword-only, both default empty —
        byte-identical to today) are ONLY applied when a NEW entry is created.
        """
        with self._lock:
            known = set(self._entries)
        entry = self._entry_for(code, name, mirrors=mirrors, expected_sha256=expected_sha256)
        fresh = entry.key not in known  # a first click approves the transport now in force; a later one is checked against it
        if self._threads.get(entry.key) and self._threads[entry.key].is_alive():
            return entry.to_dict()
        with self._lock:
            if entry.held_by is not None and entry.status in ("queued", "paused"):
                # R772(b): a held download is resumed only by "Resume the queue", whose button names the transport first and whose
                # click carries that transport's token. A Download or Resume click elsewhere puts it back in the queue, still held.
                self._requeue_held(entry, entry.held_by)
                return entry.to_dict()
        from src.ingest import kill_switch_active
        from src.safety.transport_watch import queue_mode

        if kill_switch_active():
            amode = queue_mode() if fresh else None  # read before the lock, like every settings read here
            # Airplane mode: never open a socket. Present as PAUSED (resumable), never a
            # cryptic "error" (field test 2026-06-19 #36/#41); resume re-prompts go-online.
            with self._lock:
                if entry.key in self._order:
                    self._order.remove(entry.key)
                entry.status = "paused"
                entry.error = None
                entry.paused_by = "airplane"
                entry.held_by = None
                entry.retry_at = None  # row 821: the user's click replaces a planned retry
                entry.attempts = 0
                if fresh:
                    entry.queued_mode = amode  # R772(b): a first click approves the transport now in force, as on any path
                self._save()
            return entry.to_dict()
        from src.safety.transport_watch import hold_reason

        qmode = queue_mode()  # the operator's click: what the entry is queued under, read before the lock
        with self._lock:
            if entry.held_by is not None and entry.status in ("queued", "paused"):
                self._requeue_held(entry, entry.held_by)  # held between the check above and this lock
                return entry.to_dict()
            entry.retry_at = None  # row 821: the user's click replaces a planned retry, and starts a fresh run of attempts
            entry.attempts = 0
            if not fresh and entry.status in ("queued", "paused", "error"):
                # R772(b): an entry approved earlier (queued, paused, failed, or queued before a restart) under another transport
                # than the one in force -- or one whose transport cannot be confirmed -- is HELD, named, never started on this one.
                reason = hold_reason(entry.queued_mode, qmode)
                if reason is not None:
                    self._requeue_held(entry, reason)
                    return entry.to_dict()
            entry._stopped_seq = None  # type: ignore[attr-defined]
            if self._downloading_now() >= self.max_concurrent:
                entry.status = "queued"
                entry.error = None
                entry.queued_mode = qmode
                if entry.key not in self._order:
                    self._order.append(entry.key)
                self._save()
                return entry.to_dict()
            entry.status = "downloading"  # claim the slot atomically
            entry._launch_mode = qmode  # type: ignore[attr-defined]  # the operator's click, read before the lock
            entry.queued_mode = qmode  # the transport this download was approved under, kept for a later Resume (R772(b))
            self._seq += 1
            entry._launch_seq = self._seq  # type: ignore[attr-defined]
            entry.error = None
            self._save()
        self._launch(entry)
        return entry.to_dict()

    def _requeue_held(self, entry, reason: str) -> None:
        """Put ``entry`` in the queue HELD with ``reason`` (R768/R772), keeping its place if it has one. Called with the lock held."""
        entry.status = "queued"
        entry.held_by = reason
        entry.error = None
        if entry.key not in self._order:
            self._order.append(entry.key)
        self._save()

    def pause(self, key: str) -> bool:
        key = (key or "").strip().lower()
        with self._lock:
            e = self._entries.get(key)
            if e is not None and e.status == "error" and e.retry_at is not None:
                # Row 821: Pause on a download waiting to retry stops the retry; it stays paused by the operator.
                e.status = "paused"
                e.paused_by = "operator"
                e.retry_at = None
                e.error = None  # the panel reads "paused", not "paused ConnectionError"
                self._save()
                return True
            if e is not None and e.status == "queued":
                if key in self._order:
                    self._order.remove(key)
                e.status = "paused"
                e.paused_by = "operator"
                # Cancel ends the hold with the queue place; the transport it was approved under stays, so a later per-job Resume
                # under another one is HELD again, named, by start() (R772(b)), never started on it.
                e.held_by = None
                self._save()
                return True
        stop = self._stops.get(key)
        if stop:
            stop.set()
            return True
        return False

    def resume(self, key: str) -> dict | None:
        """Resume a paused/failed region download via start() (continues the
        partial file from ``downloaded_bytes``). Returns the entry dict, or None
        for an unknown key."""
        key = (key or "").strip().lower()
        with self._lock:
            e = self._entries.get(key)
        if e is None:
            return None
        return self.start(e.code, e.name)

    def delete(self, key: str) -> bool:
        key = (key or "").strip().lower()
        self.pause(key)
        with self._lock:
            if key in self._order:
                self._order.remove(key)
            entry = self._entries.pop(key, None)
        if entry is None:
            return False
        self._rates.forget(key)
        with contextlib.suppress(OSError):
            Path(entry.dest).unlink(missing_ok=True)
        self._save()
        if self._on_delete is not None:
            self._on_delete(key)
        return True


def _start_retry_timer(delay_s: float, fn, *args) -> None:
    """Row 821: run ``fn(*args)`` once after ``delay_s`` on a daemon timer thread (it dies with the process)."""

    def _fire() -> None:
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001 - a retry that cannot be queued leaves the entry failed, never a dead thread's trace
            log_failure(_LOG, "a download retry could not be queued", exc, level=logging.WARNING)

    if download_retry.exiting():
        return  # row 840: the process is on its way out; a retry planned now gets no timer

    t = threading.Timer(delay_s, _fire)
    t.daemon = True
    t.name = "oo-osm-retry"
    t.start()


def _default_get(url: str, headers: dict):
    # Through the guarded factory: refuses while the kill switch is engaged and
    # rides the protected-mode proxy (no clearnet leak). The honest versioned UA
    # comes from the session; ``headers`` carries only request-specific fields
    # (e.g. a Range header for resume). The URL is the isolation token, so parallel
    # downloads of DIFFERENT regions each get their own Tor circuit.
    from src.safety.fetcher import guarded_session

    return guarded_session(isolation_token=url).get(
        url, headers=headers, stream=True, timeout=60
    )


def _default_head(url: str):
    from src.safety.fetcher import guarded_session

    return guarded_session(isolation_token=url).head(url, allow_redirects=True, timeout=30)


_manager: OsmDownloadManager | None = None
_MANAGER_LOCK = threading.Lock()


def _read_what_waited(key: str) -> None:
    from src.osm.read_job import note_download_done

    note_download_done(key)


def _forget_what_waited(key: str) -> None:
    from src.osm.picker import extract_for
    from src.osm.read_job import drop_wishes

    drop_wishes(lambda cc: extract_for(cc)[0] == key)


def get_manager() -> OsmDownloadManager:
    global _manager
    # Row 783: the OSM update worker reads the downloads too, so two first callers can meet; one manager, never an orphaned second.
    with _MANAGER_LOCK:
        if _manager is None:
            _manager = OsmDownloadManager(on_done=_read_what_waited, on_delete=_forget_what_waited)
        return _manager
