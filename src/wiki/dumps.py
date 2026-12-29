"""
Offline Wikipedia baseline downloader (per-language dumps, resumable).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A deliberately SEPARATE subsystem from live change-tracking: heavy, optional, and
opt-in per language edition. Downloads the official Wikimedia ``pages-articles``
dump (current article text) for a language to the data dir, with HTTP Range
**resume**, progress, pause and delete. Size is read from the server before you
commit (no guessed figures). The download loop takes an injected HTTP callable so
it is unit-tested on a tiny payload without the network.

Honest scope: this fetches the current-text dump (enwiki ≈ tens of GB; most
editions far smaller). Full edit history (terabytes) is out of scope.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

from src.ingest import download_retry
from src.ingest.download_rate import RateRegistry
from src.ingest.segmented_download import (
    choose_mirror,
    default_fetch_segment,
    default_mirror_probe,
    segmented_fetch,
)
from src.monitoring.secret_scrub import log_failure

# Module scope on purpose: ``except NetworkBlocked`` is EVALUATED when an
# exception propagates, so binding the name inside the guarded ``try`` would
# turn any earlier failure into a NameError from the handler.
from src.safety.fetcher import NetworkBlocked

_LOG = logging.getLogger(__name__)
_CHUNK = 1024 * 1024  # 1 MiB
# Parallel dump downloads (maintainer 2026-06-13). Dumps write FILES, not the
# DB, so concurrency has no single-writer contention; over Tor each download
# rides its own circuit (per-stream SOCKS isolation) so aggregate throughput
# multiplies. Bounded + conservative because dumps share ONE host
# (dumps.wikimedia.org) and per-host politeness is never traded for speed; a
# few parallel streams is normal for a bulk dump mirror. Operator-tunable via the
# power-profile knob ``dump_concurrency()`` (OO_DUMP_CONCURRENCY override, else the active
# profile; Optimized = 3, byte-identical to today), read when a manager is constructed.
# "pages-articles-multistream" is the DEFAULT for new downloads (T14): its
# companion index makes pages readable OFFLINE by direct seek — the plain
# single-stream dump is kept for legacy files but cannot be random-accessed.
DUMP_KINDS = (
    "pages-articles",
    "pages-articles-multistream",
    "pages-articles-multistream-index",
)

#: Upper bound on how many editions ONE "refresh exact sizes" action may probe.
#: The editions share a single host, so the batch is bounded AND spaced (see
#: ``DumpDownloadManager.probe_sizes``); the picker's own selection is far
#: smaller than this in practice.
MAX_SIZE_PROBE_EDITIONS = 12

#: Seconds between two size probes in one batch -- the same per-host politeness
#: interval ``src.wiki.client.WikiClient`` applies to the MediaWiki API.
DUMP_PROBE_INTERVAL_S = 1.0


@dataclass(frozen=True)
class DumpSizeReading:
    """One edition's CURRENT published dump size, or a NAMED reason it is absent.

    ``size_bytes`` is a real reading or ``None`` -- never a 0, because 0 is a
    legal size and "we could not read it" is not a measurement. ``reason`` says
    WHICH absence it is, because these mean different things to an operator and
    a single sentinel would hide the difference:

    * ``airplane`` -- the network kill switch refused the request, so nothing
      left this machine and the dump host was never contacted;
    * ``unreachable`` -- the request was made and failed (host, DNS, timeout);
    * ``no-content-length`` -- the host answered without publishing a size;
    * ``invalid-edition`` -- the code could not become a URL, so no request was
      attempted.
    """

    wiki: str
    kind: str
    url: str
    size_bytes: int | None = None
    reason: str | None = None

    def to_dict(self) -> dict:
        return {
            "wiki": self.wiki,
            "kind": self.kind,
            "url": self.url,
            "size_bytes": self.size_bytes,
            "reason": self.reason,
        }


# A Wikipedia edition code is lowercase alphanumeric segments joined by single
# hyphens (en, fr, simple, zh-min-nan, bat-smg, be-x-old, zh-classical). This
# deliberately allows MORE than the suggested ^[a-z]{2,3}(-[a-z]+)?$ (which would
# wrongly reject "simple" and multi-hyphen editions) while still forbidding the
# only thing that matters for safety: anything that could escape the dumps
# directory. The code flows into a filesystem path (dump_filename ->
# data_dir()/wiki_dumps/<code>wiki-...) AND into dump_url's path, so a "../",
# "/", "\\", whitespace or "." would be a path-traversal vector — all rejected.
_WIKI_CODE_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def validate_wiki_code(wiki: str) -> str:
    """Normalise + validate a Wikipedia edition code; raise on anything unsafe.

    Returns the lowercased, stripped code. Raises ``ValueError`` for empty input
    or any code that is not pure ``[a-z0-9]`` segments joined by single hyphens —
    blocking ``../`` / ``/`` / ``\\`` path-traversal before the value can reach a
    filesystem path or a fetch URL. The API converts the ValueError to HTTP 400.
    """
    w = (wiki or "").strip().lower()
    if not w or len(w) > 32 or not _WIKI_CODE_RE.match(w):
        raise ValueError(f"invalid Wikipedia edition code: {wiki!r}")
    return w


def dump_filename(wiki: str, kind: str) -> str:
    """Official 'latest' filename for an edition+kind (the index is .txt, not .xml)."""
    w = validate_wiki_code(wiki)
    suffix = ".txt.bz2" if kind.endswith("-index") else ".xml.bz2"
    return f"{w}wiki-latest-{kind}{suffix}"


def dump_url(wiki: str, kind: str = "pages-articles-multistream") -> str:
    """Official 'latest' dump URL for a language edition."""
    w = validate_wiki_code(wiki or "en")
    return f"https://dumps.wikimedia.org/{w}wiki/latest/{dump_filename(w, kind)}"


@dataclass
class DownloadEntry:
    key: str
    wiki: str
    kind: str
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
    # inputs — EMPTY for every real catalog entry today (no verified mirror list
    # or per-file checksum could be confirmed from this sandbox; see
    # src.ingest.segmented_download's module docstring). Dormant by construction:
    # blank fields fall straight through to the proven single-stream path below.
    mirrors: list[str] = field(default_factory=list)
    expected_sha256: str = ""
    # Row 821: a TRANSIENT failure (a dropped connection, a timeout, a 429 or 5xx) is tried again by itself. ``attempts`` counts
    # the failed attempts in a row without a byte of progress; ``retry_at`` is when the next one is due (epoch seconds) while the
    # status is "error", None when it will not retry by itself (a permanent failure, or the attempts are used up).
    attempts: int = 0
    retry_at: float | None = None
    # The most bytes any attempt had on disk: only growth past it counts as progress (a server that ignores Range and drops
    # at the same place never restarts the count).
    high_water: int = 0
    # The attempts this failure gets (``download_retry.attempt_limit``: fewer for a proxy failure); 0 = the default.
    attempt_cap: int = 0

    def state_dict(self) -> dict:
        """What the state file holds: the fields, with only the coarse transport kind (R772(b); never the keyed identity)."""
        from src.safety.transport_watch import coarse

        return {**asdict(self), "queued_mode": coarse(self.queued_mode)}

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("queued_mode", None)  # R772(b): what the transport was is the server's business; the page gets held_by and a token
        d["paused_by"] = self.paused_by if self.status == "paused" else None
        d["held_by"] = self.held_by if self.status == "queued" else None
        d["retry_at"] = self.retry_at if self.status == "error" else None
        d["max_attempts"] = self.attempt_cap or download_retry.MAX_ATTEMPTS
        d["percent"] = (
            round(100.0 * self.downloaded_bytes / self.total_bytes, 1) if self.total_bytes else 0.0
        )
        return d


class DumpDownloadManager:
    """Manages resumable dump downloads with persisted state under the data dir."""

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
    ):
        from src.paths import data_dir

        self.base_dir = Path(base_dir) if base_dir else (data_dir() / "wiki_dumps")
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.base_dir / "downloads.json"
        self._http_get = http_get
        self._http_head = http_head
        # Injected so a size-probe batch is testable without waiting out the real
        # per-host politeness interval (a test that compresses time must compress
        # the throttle too).
        self._sleep = time.sleep
        self._probe_interval_s = DUMP_PROBE_INTERVAL_S
        # Row 821: the clock and the timer of the automatic retry, injected so a test drives the backoff without waiting it out.
        self._clock = time.time
        self._start_timer = _start_retry_timer
        # C11: injectable for tests; the real defaults route through the guarded
        # factory with per-segment/per-mirror isolation tokens (never used unless
        # an entry actually carries mirrors/expected_sha256 — see DownloadEntry).
        self._mirror_probe = mirror_probe or default_mirror_probe
        self._fetch_segment = fetch_segment or default_fetch_segment
        self._segment_min_bytes = (
            segment_min_bytes if segment_min_bytes and segment_min_bytes > 0 else 1024 * 1024
        )
        self._entries: dict[str, DownloadEntry] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._stops: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._seq = 0  # R768: launch order, so downloads stopped together re-queue in the order they ran
        self._save_lock = threading.Lock()  # state-file writes only (see _save)
        # PERF-09: owner-measured bytes-over-time, one sampler per key.
        # In-memory ONLY and deliberately not in _save(): a rate restored
        # from a state file describes a transfer that is no longer running.
        self._rates = RateRegistry(live="bytes_wiki")
        # Up to ``max_concurrent`` downloads run in PARALLEL (maintainer
        # 2026-06-13). When MORE dumps are requested than the capacity, the
        # excess becomes a REAL, reorderable queue (the T9 fr-before-en
        # acceptance case still holds) -- parallelism adds speed without losing
        # prioritisation. Persisted with the entries.
        from src.config.power_profiles import dump_concurrency

        self.max_concurrent = (
            max_concurrent if max_concurrent and max_concurrent > 0 else dump_concurrency()
        )
        self._order: list[str] = []
        self._load()

    # -- state ------------------------------------------------------------- #

    def _load(self) -> None:
        if self.state_path.exists():
            try:
                raw = json.loads(self.state_path.read_text("utf-8"))
                if isinstance(raw, dict) and "entries" in raw:
                    self._order = [k for k in raw.get("queue_order", []) if isinstance(k, str)]
                    raw = raw["entries"]
                for k, v in raw.items():
                    self._entries[k] = DownloadEntry(
                        **{f: v[f] for f in DownloadEntry.__annotations__ if f in v}
                    )
            except Exception as exc:  # noqa: BLE001 - a bad state file must not crash startup
                log_failure(_LOG, "wiki dumps state unreadable; ignoring", exc, level=logging.WARNING)
        # No worker thread survives a process restart, so a persisted
        # "downloading" status is stale -- demote it to "paused" (the partial
        # file is kept and resumable) rather than leaving a phantom that would
        # block a parallel slot forever. Honest state after a restart; nothing
        # re-fetches here (zero-network boot stands).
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
                # Row 821: the retry timer died with the process. Nothing is fetched at boot (zero-network boot); the entry reads
                # as stopped by the restart, and "Resume all" (or its own Resume) continues it.
                e.status = "paused"
                e.paused_by = "restart"
                e.error = None
                e.retry_at = None

    def _save(self) -> None:
        # Serialized: the worker thread saves progress while the API thread
        # saves queue changes — both used ONE tmp path, so an interleaved
        # write/replace pair crashed with FileNotFoundError (caught by CI on
        # test_queue_order_survives_a_reload). The snapshot is taken under the
        # same lock so each written state file is internally consistent.
        with self._save_lock:
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "entries": {k: e.state_dict() for k, e in self._entries.items()},
                        "queue_order": list(self._order),
                    },
                    indent=2,
                ),
                "utf-8",
            )
            tmp.replace(self.state_path)

    def _downloading_now(self) -> int:
        # Count by STATUS, not thread liveness: a slot is claimed (status set to
        # "downloading" under the lock) the instant it is selected, BEFORE its
        # thread starts -- so concurrent _pump/start calls can never over-launch
        # past max_concurrent. _download always reaches a terminal status
        # (done/error/paused), and _load demotes any stale "downloading", so this
        # never sticks.
        return sum(1 for e in self._entries.values() if e.status == "downloading")

    def _launch(self, entry: DownloadEntry) -> None:
        stop = threading.Event()

        def _run() -> None:
            from src.safety import transport_watch as tw

            # R768: the whole download is ONE run, started on the transport the launch decision read; every session it builds
            # (probe, size read, segments, the body) checks that one watch, so a switch in between stops it rather than moving it.
            mode = getattr(entry, "_launch_mode", None)
            with tw.run(tw.for_launch(mode)) if mode else contextlib.nullcontext():
                self._download(entry, stop)
            self._pump()  # a finished/paused/errored slot frees the queue

        t = threading.Thread(target=_run, name=f"oo-dump-{entry.key}", daemon=True)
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
                            log_failure(_LOG, f"dump download state for {entry.key} could not be saved", save_exc, level=logging.WARNING)
            raise

    def _pump(self) -> None:
        """Start QUEUED entries until ``max_concurrent`` are in flight, FIFO over
        the operator-reorderable queue. PARALLEL by design: each selected entry
        claims its slot (status -> "downloading") UNDER THE LOCK before launch, so
        two concurrent pumps can never exceed the capacity; the launch itself runs
        outside the lock."""
        from src.ingest import kill_switch_active
        from src.safety.transport_watch import hold_reason, mode_now

        if download_retry.exiting():
            # Row 851: the app is stopping (the note the retry timers read, row 840). A download that ends now frees its slot
            # and pumps; nothing is started on a process that is going down. Every entry stays as it is, queued, as after any
            # stop: the next start reads it queued, and the operator's Resume or Download click starts it.
            return
        mode = mode_now()  # one reading of the transport identity for the whole queue, taken before the lock
        to_launch: list[DownloadEntry] = []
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
                log_failure(_LOG, f"dump download for {entry.key} could not start a worker", exc, level=logging.WARNING)

    def reorder(self, keys: list[str]) -> list[str]:
        """Reorder the QUEUED downloads (the fr-before-en acceptance case).
        Unknown/non-queued keys are ignored; queued keys missing from the
        request keep their relative order at the tail. Returns the new order."""
        with self._lock:
            queued = [k for k in self._order if self._entries.get(k) and self._entries[k].status == "queued"]
            wanted = [k for k in keys if k in queued]
            tail = [k for k in queued if k not in wanted]
            self._order = wanted + tail
            self._save()
            return list(self._order)

    def resume_held(self, mode: str | None = None, *, everything: bool = False) -> int:
        """R768's queue ruling: the operator's ONE click that resumes the whole queue, in order, under the transport now in force.

        Every queued entry is re-stamped with the mode of this click and its hold lifted; each then passes that mode's own rules as
        it starts (the protected transport, or a refusal by name). Under unreadable settings the pump holds them again, with that
        reason. Returns how many were held.

        ``everything`` is row 821's "Resume all": the same click also puts every PAUSED or FAILED download back in the queue, ahead
        of the ones that were waiting (they had started before them), in the order they were added, re-stamped with the same mode
        (the button names it first, R772) and with their retry count cleared. Under airplane mode it leaves them as they are: the
        route refuses then anyway, and the pump would only show them paused by airplane mode. Returns how many it resumed."""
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
        with self._lock:
            entries = list(self._entries.values())
        out = []
        transport: tuple[str, str] | None = None
        for e in entries:
            d = e.to_dict()
            # PERF-09: the measurement rides BESIDE the byte counts, and
            # says so when there is nothing to report rather than 0.
            d["rate"] = self._rates.snapshot(
                e.key, total_bytes=e.total_bytes or None, done_bytes=e.downloaded_bytes
            )
            if d.get("retry_at") is not None:
                d["retry_in_s"] = max(0, round(d["retry_at"] - self._clock()))
            if d.get("held_by") or e.status in ("paused", "error"):
                # R772: the panel says, before the click, which transport "Resume the queue" (or row 821's "Resume all") would use
                # now, and sends its token back with the click, so a transport that changed in between is refused rather than used
                if transport is None:
                    from src.safety.transport_watch import (
                        display_token,
                        hold_reason,
                        mode_now,
                        resume_transport,
                    )

                    tid = mode_now()
                    transport = (resume_transport(tid), display_token(tid))
                d["resume_transport"], d["resume_token"] = transport
                # R1255: whether a Resume would go over the transport this download was approved on, by the rule ``start`` holds it with.
                # The terminal panel posts a resume only on True.
                d["resume_as_approved"] = not d.get("held_by") and hold_reason(e.queued_mode, tid) is None
            out.append(d)
        return out

    # -- size probe -------------------------------------------------------- #

    def probe_size(self, wiki: str, kind: str = "pages-articles") -> int | None:
        """Return the server-reported size in bytes (HEAD), or None.

        Kept as the two-state answer its existing callers read. ``probe_sizes``
        is the same reading with the REASON attached, and both go through the
        one ``_read_url_size`` implementation so the two can never disagree.
        """
        return self._read_url_size(dump_url(wiki, kind)).size_bytes

    def probe_sizes(
        self,
        wikis: Sequence[str],
        kind: str = "pages-articles-multistream",
        *,
        max_editions: int = MAX_SIZE_PROBE_EDITIONS,
        # NOTE: `Sequence[...]`, not `list[...]`. This class defines a method
        # named `list`, which shadows the builtin for every annotation declared
        # after it in the class body -- mypy reports "Function ... .list is not
        # valid as a type". Recorded lesson, reproduced here.
    ) -> Sequence[DumpSizeReading]:
        """Read the CURRENT server-published size of one dump per edition.

        ONE operator action, several editions: the picker is multi-select and the
        old per-edition button read only the first of them. Each edition is one
        HEAD against the very URL the download itself would fetch, so the figure
        is the same one the download reports -- never a second, differently-derived
        number (the recorded "two functions answering one question from different
        sources" defect).

        POLITENESS: the editions share ONE host (dumps.wikimedia.org), so the
        requests are spaced by ``_probe_interval_s`` exactly as ``WikiClient``
        spaces its API calls, and the batch is bounded at ``max_editions``.

        HONESTY: an edition whose size could not be read gets ``size_bytes=None``
        with a NAMED ``reason`` -- never a 0 and never a silent omission. The
        three reasons mean genuinely different things and must not share a value:
        ``airplane`` (the kill switch refused it, so NOTHING left this machine),
        ``unreachable`` (the request was made and failed) and ``no-content-length``
        (the host answered without publishing a size).
        """
        seen: list[str] = []
        for w in wikis:
            code = (w or "").strip().lower()
            if code and code not in seen:
                seen.append(code)
        out: list[DumpSizeReading] = []
        for i, code in enumerate(seen[: max(0, max_editions)]):
            if i:
                self._sleep(self._probe_interval_s)
            try:
                url = dump_url(code, kind)
            except ValueError:
                # An unusable edition code never becomes a request; it is
                # reported as a refusal rather than dropped from the answer.
                out.append(
                    DumpSizeReading(wiki=code, kind=kind, url="", size_bytes=None,
                                    reason="invalid-edition")
                )
                continue
            out.append(self._read_url_size(url, wiki=code, kind=kind))
        return out

    def _read_url_size(
        self, url: str, *, wiki: str = "", kind: str = ""
    ) -> DumpSizeReading:
        """One HEAD; the size when the host published one, else a NAMED reason."""
        head = self._http_head or _default_head
        try:
            resp = head(url)
            cl = resp.headers.get("Content-Length")
        except NetworkBlocked:
            # Airplane mode refused it: no request was made, so this is a fact
            # about THIS MACHINE, not about the dump host. Saying "unreachable"
            # here would send an operator hunting a server that is fine.
            return DumpSizeReading(wiki=wiki, kind=kind, url=url,
                                   size_bytes=None, reason="airplane")
        except Exception:  # noqa: BLE001 - a transport failure is not a size of 0
            return DumpSizeReading(wiki=wiki, kind=kind, url=url,
                                   size_bytes=None, reason="unreachable")
        try:
            size = int(cl) if cl else None
        except (TypeError, ValueError):
            size = None
        if size is None:
            return DumpSizeReading(wiki=wiki, kind=kind, url=url,
                                   size_bytes=None, reason="no-content-length")
        return DumpSizeReading(wiki=wiki, kind=kind, url=url, size_bytes=size, reason=None)

    # -- download ---------------------------------------------------------- #

    def _entry_for(
        self,
        wiki: str,
        kind: str,
        *,
        mirrors: Sequence[str] | None = None,
        expected_sha256: str = "",
    ) -> DownloadEntry:
        key = f"{wiki.lower()}:{kind}"
        e = self._entries.get(key)
        if e is None:
            dest = self.base_dir / dump_filename(wiki, kind)
            e = DownloadEntry(
                key=key,
                wiki=wiki.lower(),
                kind=kind,
                url=dump_url(wiki, kind),
                dest=str(dest),
                mirrors=list(mirrors or []),
                expected_sha256=expected_sha256,
            )
            self._entries[key] = e
            self._save()
        return e

    def _download_segmented(
        self, entry: DownloadEntry, fetch_url: str, dest: Path, resume: int = 0
    ) -> bool:
        """C11: attempt a segmented multi-circuit fetch. Returns True when it
        engaged and the file is written + entry updated; False when it declines
        (no size known, too large, or too small to split — the caller falls
        back to the proven sequential path). RAISES when it engaged but
        ``reassemble``'s integrity check failed — a corrupt/short segment must
        surface as a genuine download error (the caller's own except records
        it), never a silently-downgraded fallback that could mask a tampered
        fetch."""
        total = self._read_url_size(fetch_url).size_bytes or entry.total_bytes
        if not total:
            return False
        # PERF-09: the same owner-measured registry the sequential path uses —
        # never a second, parallel rate mechanism (invariant #20). This method
        # is only ever entered with resume==0 (the caller's own fresh-start
        # gate), but the real value is threaded through rather than hardcoded.
        rate = self._rates.start(entry.key, resume)
        # segmented_fetch's own fetch_segment contract is (url, start, end) ->
        # bytes, run concurrently across a ThreadPoolExecutor -- segments land
        # in COMPLETION order, not byte order, so this closure only needs a
        # monotonically increasing running total for RateSampler to compute a
        # real throughput from, never byte-exact positional accuracy.
        received = 0
        received_lock = threading.Lock()

        def _observed_fetch_segment(url: str, start: int, end: int) -> bytes:
            nonlocal received
            chunk = self._fetch_segment(url, start, end)
            with received_lock:
                received += end - start
                rate.observe(received)
            return chunk

        data = segmented_fetch(
            fetch_url,
            total_bytes=total,
            expected_sha256=entry.expected_sha256,
            fetch_segment=_observed_fetch_segment,
            min_seg=self._segment_min_bytes,
        )
        if data is None:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Atomic (audit P15, as src/geo/osm_downloads.py): through the one owner of atomic writes, so a crash mid-write leaves no file at the name a
        # later start would resume from, and no half dump under its real name.
        from src.safety.file_lock import atomic_replace

        atomic_replace(dest, data)
        entry.total_bytes = len(data)
        entry.downloaded_bytes = len(data)
        entry.status = "done"
        entry.error = None
        self._save()
        return True

    def _download(
        self, entry: DownloadEntry, stop_event: threading.Event | None = None
    ) -> DownloadEntry:
        """Run the (resumable) download loop. Synchronous; used by start() in a thread."""
        from src.ingest import kill_switch_engaged_since, kill_switch_epoch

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
                and self._download_segmented(entry, fetch_url, dest, resume)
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
            # PERF-09: the owner starts its OWN measurement window here, which is
            # also the resume point -- so a download that sat paused for a day is
            # never charged for that time, and the partial file's existing bytes
            # are a starting point rather than progress made just now.
            rate = self._rates.start(entry.key, resume)
            from src.ingest import kill_switch_active

            with open(dest, mode) as fh:
                for chunk in resp.iter_content(_CHUNK):
                    # The transfer's window narrows to one chunk (R617, R614): the socket guard refuses new connects and never cuts
                    # an open stream, so a failure after the check below passed is the transfer's own unless a Stop touched the
                    # read since. Taken BEFORE the check, so a Stop landing between the two is in it.
                    epoch = kill_switch_epoch()
                    # Pause (resumable) on an explicit Pause OR when airplane mode
                    # engages MID-DOWNLOAD: the kill switch must halt an already-open
                    # file download, not only refuse new fetches (field test 2026-06-19
                    # #36 — downloads kept running after airplane). A partial file is
                    # left on disk; resume continues it via an HTTP Range request.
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
                    # PERF-09: measured where the bytes actually land. A client
                    # dividing two polled counters would be measuring the task
                    # manager's own adaptive poll as much as the transfer.
                    rate.observe(entry.downloaded_bytes)
            if entry.total_bytes and entry.downloaded_bytes < entry.total_bytes:
                # Row 821: the body ended before the length the server announced. Never "done": a transient failure, continued by
                # Range on the next attempt.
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
                entry.error = download_retry.download_failure_label(exc)
                failure = exc
                retry_at = self._plan_retry(entry, exc, stop_event)
        if failure is not None or stopped:
            # Saved and logged AFTER the handler, as osm_downloads does: a save that fails (a full disk is the likely reason a
            # download just failed) then raises with no exception to chain, and the thread's excepthook would otherwise print the
            # original one, unscrubbed.
            try:
                self._save()
            except Exception as save_exc:  # noqa: BLE001 - the worker thread must not die on its own bookkeeping
                log_failure(_LOG, f"dump download state for {entry.key} could not be saved", save_exc, level=logging.WARNING)
        if failure is not None:
            log_failure(_LOG, f"dump download failed for {entry.key}", failure, level=logging.WARNING)
            if retry_at is not None:
                # Row 840: the timer is a daemon thread no stop joins; fired after a shutdown was noted, it does nothing.
                due = download_retry.unless_shutdown(self._retry_due)
                self._start_timer(max(0.0, retry_at - self._clock()), due, entry.key, retry_at)
        return entry

    def _plan_retry(self, entry: DownloadEntry, exc: BaseException, stop_event: threading.Event | None = None) -> float | None:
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
        """Row 821: the retry timer fired. The entry goes back to the HEAD of the queue (it was running before the ones waiting)
        with the transport it was approved under, and the pump decides as for any queued entry: under airplane mode it is shown
        paused by airplane mode, under another transport it is HELD with the reason (R768/R772), at capacity it waits its turn.
        Nothing happens when the entry changed since (resumed, paused, deleted, or a newer retry planned). Returns True when
        it re-queued the entry."""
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
        wiki: str,
        kind: str = "pages-articles",
        *,
        mirrors: Sequence[str] | None = None,
        expected_sha256: str = "",
    ) -> dict:
        """Begin or resume a download in a background thread.

        ``mirrors``/``expected_sha256`` (C11, keyword-only, both default empty —
        byte-identical to today) are ONLY applied when a NEW entry is created;
        they seed the entry once, an existing entry keeps whatever it already
        has (mirroring how ``dest``/``url`` are fixed at creation too).
        """
        if kind not in DUMP_KINDS:
            raise ValueError(f"unknown dump kind {kind!r}; use one of {DUMP_KINDS}")
        with self._lock:
            known = set(self._entries)
        entry = self._entry_for(wiki, kind, mirrors=mirrors, expected_sha256=expected_sha256)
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
            # cryptic "error" (field test 2026-06-19 #36/#41). The UI's resume re-prompts
            # the go-online consent (ensureOnline) before calling start() again.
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
                # Capacity full: a visible, reorderable queue, never a competing
                # thread (T9 arbitration). The excess waits its turn.
                entry.status = "queued"
                entry.error = None
                entry.queued_mode = qmode
                if entry.key not in self._order:
                    self._order.append(entry.key)
                self._save()
                return entry.to_dict()
            # Claim the slot atomically (status set under the lock) so a rapid
            # second start() cannot race past max_concurrent before the worker
            # thread marks it downloading.
            entry.status = "downloading"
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
        """Resume a paused/failed download by re-entering the queue / starting a
        slot — start() continues the partial file from ``downloaded_bytes`` via an
        HTTP Range request. Returns the entry dict, or None for an unknown key."""
        with self._lock:
            e = self._entries.get(key)
        if e is None:
            return None
        return self.start(e.wiki, e.kind)

    def delete(self, key: str) -> bool:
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
        return True


def _start_retry_timer(delay_s: float, fn, *args) -> None:
    """Row 821: run ``fn(*args)`` once after ``delay_s`` on a daemon timer thread (it dies with the process; ``_load`` then shows
    the entry paused by the restart)."""

    def _fire() -> None:
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001 - a retry that cannot be queued leaves the entry failed, never a dead thread's trace
            log_failure(_LOG, "a download retry could not be queued", exc, level=logging.WARNING)

    if download_retry.exiting():
        return  # row 840: the process is on its way out; a retry planned now gets no timer

    t = threading.Timer(delay_s, _fire)
    t.daemon = True
    t.name = "oo-dump-retry"
    t.start()


def _default_get(url: str, headers: dict):
    # Through the guarded factory: a multi-GB dump download now refuses while the
    # kill switch is engaged and rides the protected-mode proxy (no clearnet
    # leak). The honest versioned UA comes from the session; ``headers`` carries
    # only request-specific fields (e.g. a Range header for resume). The URL is
    # the isolation token, so parallel downloads of DIFFERENT dumps each get
    # their own Tor circuit (over a SOCKS proxy) instead of sharing one.
    from src.safety.fetcher import guarded_session

    return guarded_session(isolation_token=url).get(
        url, headers=headers, stream=True, timeout=60
    )


def _default_head(url: str):
    from src.safety.fetcher import guarded_session

    return guarded_session(isolation_token=url).head(url, allow_redirects=True, timeout=30)


_manager: DumpDownloadManager | None = None


def get_manager() -> DumpDownloadManager:
    global _manager
    if _manager is None:
        _manager = DumpDownloadManager()
    return _manager
