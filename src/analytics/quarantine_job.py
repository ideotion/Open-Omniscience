"""
Retroactive QUARANTINE job.

NAV-SOUP SPECIMEN ruling (2026-07-20) row 5 EXECUTION SCOPE + the 2026-07-23 field-feedback S3.2
sign-off (A2/A3): legacy non-article junk sits in the DB (predating the #659 ingest-door filter
and the PROSE GATE), and "the Slice-4a retroactive QUARANTINE carry-over is what removes it". This
module is the resumable job chassis (mirrors ``ReindexJobManager``: state machine, worker thread,
persisted cursor, batching, progress/ETA, pause/resume/cancel) that runs it.

WRITE IS OPT-IN, DRY-RUN IS THE DEFAULT (the binding S3 execution gate): :func:`default_quarantine_
candidates_batch` takes a ``write: bool = False`` parameter. With ``write=False`` (the default,
byte-identical to the original scaffold's behaviour) it only DETECTS candidates (the #659 URL-shape
rules via ``classify_non_article`` + the opt-in PROSE GATE) and reports them in the batch's tally --
a dry-run count + a bounded id sample, no side effect. With ``write=True`` it ADDITIONALLY stamps
each detected candidate's ``Article.quarantined``/``quarantine_reason``/``quarantine_criteria_
version``/``quarantined_at`` columns -- REVERSIBLE by construction (a stamp, never a delete; nothing
about the row, its keywords, or its provenance is touched otherwise) and idempotent (an
already-quarantined row is skipped, never re-stamped/double-counted).

``QuarantineJobManager`` IS now wired into the app (:func:`get_quarantine_manager` + ``/api/jobs``,
mirroring ``ReindexJobManager``'s own wiring) -- but STARTING A REAL WRITE RUN is still a deliberate
choice per call (``write=True`` on ``start()``/the endpoint; the default stays dry-run/detection-
only), consistent with the brief's own binding order: S3.1's calibration report ships and is
REVIEWED before any real write executes against a maintainer's corpus.

NOT covered by this module (explicitly out of scope, a follow-up): quarantined articles' existing
KEYWORD MENTIONS are left exactly as they are -- a "Re-index the whole corpus" / "Clean up
keywords" pass (the existing reindex job) is the honest, separate, real-cost way to clear their
contribution from keyword aggregates; running it is the operator's own choice after a quarantine
batch, never chained automatically here.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.database.corpus_lease import corpus_lease
from src.shared import import_owns_the_machine as _import_owns_the_machine

_BATCH = 300  # candidates scanned per loop iteration (mirrors ReindexJobManager's _BATCH)

#: How often a parked job re-checks whether the import still owns the machine.
_EXCLUSIVE_POLL_S = 5.0


_STATE_FILE = "quarantine_job.json"  # OWN state file -- never touches reindex_job.json


def _default_session():
    from src.database.session import SessionLocal

    return SessionLocal()


_ID_SET_CHUNK = 900  # SQLite bound-variable safety (the fts_ids/.in_() chunking precedent)

#: Article ids the job keeps per signal for the operator's spot-check (a DISPLAY sample: it is read on
#: one page, and it is not a rate). It also bounds the persisted state, which is rewritten every chunk:
#: MEASURED 2026-10-17 with the manager's own ``_save``, 20 ids of seven digits for each of the 15
#: signals a run can name (7 URL/body, 2 stub, 6 index-page-tier) = 3,063 bytes added to a 868-byte
#: state file (3,931 in all); about 205 bytes per signal.
SAMPLE_PER_SIGNAL = 20


def _sample_rank(signal: str, article_id: int) -> str:
    """Order in which a candidate is kept in the sample: the SMALLEST hashes win. Depends only on the
    signal and the id, so the sample is the same for the same corpus whatever order the chunks came in
    and across a pause, a resume or a restart (a running-count reservoir would not survive those)."""
    import hashlib

    return hashlib.sha256(f"{signal}:{article_id}".encode()).hexdigest()


def merge_samples(
    kept: dict[str, list[int]], found: dict[str, list[int]], per_signal: int = SAMPLE_PER_SIGNAL
) -> dict[str, list[int]]:
    """``kept`` plus the candidates ``found`` in a chunk, cut to the ``per_signal`` smallest ranks."""
    out = {sig: list(ids) for sig, ids in kept.items()}
    for sig, ids in found.items():
        merged = sorted(set(out.get(sig, [])) | {int(i) for i in ids}, key=lambda i: _sample_rank(sig, i))
        out[sig] = merged[:per_signal]
    return out


def _stamp_chunks(to_write: dict[int, str]) -> list[tuple[str, list[int]]]:
    """``(reason, ids)`` pairs, each at most :data:`_ID_SET_CHUNK` ids, in ascending id order within a reason."""
    by_signal: dict[str, list[int]] = {}
    for aid in sorted(to_write):
        by_signal.setdefault(to_write[aid], []).append(aid)
    out: list[tuple[str, list[int]]] = []
    for signal in sorted(by_signal):
        ids = by_signal[signal]
        out.extend((signal, ids[i : i + _ID_SET_CHUNK]) for i in range(0, len(ids), _ID_SET_CHUNK))
    return out


def _stamp_chunk(session, ids: list[int], signal: str, criteria_version, now) -> list[int]:
    """Stamp ``ids`` not already quarantined, in ONE statement; returns the ids this UPDATE changed (RETURNING)."""
    from sqlalchemy import update

    from src.database.models import Article

    stmt = (
        update(Article)
        .where(Article.id.in_(ids), Article.quarantined.isnot(True))
        .values(quarantined=True, quarantine_reason=signal, quarantine_criteria_version=criteria_version, quarantined_at=now)
        .returning(Article.id)
        .execution_options(synchronize_session=False)
    )
    return [int(r[0]) for r in session.execute(stmt)]


def _queued_among(session, ids: list[int]) -> set[int]:
    """Which of ``ids`` are in the screening queue, read in the caller's transaction (R830)."""
    from sqlalchemy import select

    from src.database.models import ScreeningPending

    out: set[int] = set()
    for i in range(0, len(ids), _ID_SET_CHUNK):
        out.update(
            int(r[0])
            for r in session.execute(
                select(ScreeningPending.article_id).where(ScreeningPending.article_id.in_(ids[i : i + _ID_SET_CHUNK]))
            )
        )
    return out


def _release_pending(session, ids: list[int]) -> int:
    """Remove ``ids`` from the screening queue (R830), in the caller's transaction; how many rows left it."""
    from sqlalchemy import delete

    from src.database.models import ScreeningPending

    gone = 0
    for i in range(0, len(ids), _ID_SET_CHUNK):
        res = session.execute(
            delete(ScreeningPending)
            .where(ScreeningPending.article_id.in_(ids[i : i + _ID_SET_CHUNK]))
            .execution_options(synchronize_session=False)
        )
        gone += int(res.rowcount or 0)
    return gone


def judge_one(
    url: str | None,
    word_count: int | None,
    content: str | None,
    language: str | None,
    detected_language: str | None,
    *,
    include_prose_gate: bool = True,
    include_stubs: bool = False,
    index_page_tiers: frozenset[int] | set[int] | None = None,
) -> str | None:
    """The junk screening's verdict on ONE article: the signal that marks it, or None. The one rule path: the batch judge
    below and the import into a library part (row 1084, R1053) both call it, so the two can never disagree."""
    from src.ingest.furniture import stub_verdict
    from src.ingest.non_article import _ARTICLE_MIN_WORDS, classify_index_page, classify_non_article
    from src.services.prose_gate import prose_gate_verdict

    wc, lang, detected = word_count, language, detected_language
    verdict = classify_non_article(url or "", word_count=wc)  # URL-shape rules (text=None)
    signal: str | None = verdict.signal if verdict is not None else None
    if signal is None and index_page_tiers:
        idx = classify_index_page(url or "")
        if idx is not None and idx.tier in index_page_tiers:
            signal = f"index_page_tier{idx.tier}:{idx.signal}"
    if signal is None and include_prose_gate and wc is not None and wc >= _ARTICLE_MIN_WORDS:
        prose_verdict = prose_gate_verdict(content or "", language=lang or detected)
        signal = prose_verdict.signal if prose_verdict is not None else None
    if signal is None and include_stubs and wc is not None and wc < _ARTICLE_MIN_WORDS:
        # THIN bodies only: a menu-line body or a subscriber prompt (src.ingest.furniture).
        # Needs the text, so it cannot ride the URL-shape call above.
        stub = stub_verdict(content or "")
        signal = stub[0] if stub is not None else None
    return signal


def default_quarantine_candidates_batch(
    session: Any,
    *,
    after_id: int = 0,
    limit: int = _BATCH,
    include_prose_gate: bool = True,
    include_stubs: bool = False,
    include_host_mismatch: bool = False,
    write: bool = False,
    criteria_version: str | None = None,
    article_ids: list[int] | None = None,
    index_page_tiers: frozenset[int] | set[int] | None = None,
    collect_ids: bool = False,
    release_pending: bool = False,
    defer_epoch_bump: bool = False,
) -> dict[str, Any]:
    """The default per-batch WORK FUNCTION: DETECT already-flagged non-article candidates (the
    #659 URL-shape rules via ``classify_non_article``, plus the opt-in NAV-SOUP PROSE GATE for
    ``>= _ARTICLE_MIN_WORDS`` bodies) ordered by id after ``after_id`` -- a resumable, chunked
    version of :func:`src.analytics.non_article_scan.scan_non_article_candidates`.

    ``include_stubs`` (default OFF, so the automatic ``article_ids=`` + ``write=True`` callers --
    restore-merge and the newsletter import -- mark nothing new): also reads thin bodies
    (``< _ARTICLE_MIN_WORDS``) for the menu-line / subscriber-prompt stub signals of
    :mod:`src.ingest.furniture`. Only a caller that asks (the dry run that produces the
    operator's counts) turns it on. ``store_fetched`` does NOT apply these signals to new ingest.

    ``include_host_mismatch`` (default OFF): also REPORT, per batch, how many articles sit on a site
    other than their source's own (:mod:`src.ingest.host_mismatch`), under the result's
    ``host_mismatch`` key (``mismatch`` / ``unknown`` counts) and, with ``collect_ids``, the ids under
    ``ids_by_reason["host_mismatch"]``. It is a fact about where a page lives, not a verdict, so it is
    NEVER a quarantine signal: it adds nothing to ``by_reason``/``quarantined_ids`` and nothing is
    stamped for it even with ``write=True``.

    ``write=False`` (the default): DRY-RUN, no database mutation -- "quarantining" here means
    reporting a candidate's id in ``quarantined_ids``, exactly the original scaffold's behaviour.
    ``write=True``: additionally STAMPS each detected candidate (idempotent -- an already-
    quarantined row, per ``Article.quarantined is True``, is skipped and never re-counted/
    re-stamped, so re-running over the same range after a partial write is always safe).
    ``criteria_version`` defaults to :data:`src.analytics.criteria_calibration.CRITERIA_VERSION`
    when not given.

    ``article_ids`` (2026-07-23, S3.3 import-time screening): when given, scans EXACTLY that
    explicit id set instead of the ``after_id``/``limit`` range -- ``after_id``/``limit`` are then
    ignored and every id in ``article_ids`` is scanned in ONE call (chunked internally under
    SQLite's bound-variable cap, mirroring the ``fts_ids``/``.in_()`` chunking precedent in
    ``src/api/main.py`` -- never truncated to ``limit``, since this is a one-shot scan over an
    EXACT, already-bounded set such as a merge/import batch's newly-inserted article ids, not a
    resumable paginated range). ``done`` is always ``True`` in this mode (there is no further
    range to resume); ``last_id`` reports the highest id actually scanned. Purely additive: the
    ``after_id``/``limit`` range path is completely unchanged when ``article_ids`` is ``None``.

    ``index_page_tiers`` (2026-08-11, the source-quality export): OPT-IN, default ``None`` =
    the contract above is byte-unchanged. When given (e.g. ``{1}``), an article the body guard
    KEEPS is additionally detected when its URL is listing-shaped at one of those tiers -- the
    population measured at 8.10% of an unbiased random control, of which 36 were hand-read and
    36/36 were listings. Tier 1 is where a real article is structurally impossible (a homepage
    has no path segment for a slug); tier 2 is a listing by convention where one could live, so
    it wants review before a write run rather than a default. The reason string is prefixed
    ``index_page_tier{n}:`` so a quarantine from this reading is always distinguishable -- and
    reversible -- separately from the ingest gate's own signals.

    ``collect_ids`` (default False): also return ``ids_by_reason`` (this batch's candidate ids per
    signal) for the job's spot-check sample. Only the job asks; the import-time callers store this
    function's whole result in their saved reports and must not gain an unbounded key.

    ``release_pending`` (R830, row 408 PR 3; needs ``article_ids`` and ``write=True``): the screening worker's call. In the SAME
    commit as the stamps, the ids judged here leave ``screening_pending``, so the aggregates count the articles that passed and
    the queue never says "not screened" of one that was. The corpus epoch is bumped whenever a row leaves the queue, so the
    rollups built without those articles rebuild with them. ``released`` in the result says how many left.

    ``defer_epoch_bump`` (with ``release_pending``): the worker's chunks would otherwise bump the epoch once each, and every bump
    makes the rollups rebuild. A chunk whose stamps all fell on articles that were still queued changes nothing a rollup counts
    until the release is seen (a queued article is already out of every build), so its bump is left to the caller, which bumps
    once for the whole drain; ``epoch_bump_owed`` in the result says so. A stamp on an article that was NOT queued still bumps
    here, strictly, in the same commit."""
    from src.analytics.criteria_calibration import CRITERIA_VERSION
    from src.database.models import Article, HostMismatchConfirmed, Source
    from src.ingest.host_mismatch import check_host

    criteria_version = criteria_version or CRITERIA_VERSION

    quarantined_ids: list[int] = []
    by_reason: dict[str, int] = {}
    ids_by_reason: dict[str, list[int]] = {}  # this batch's candidates per signal (ids only)
    to_write: dict[int, str] = {}  # id -> signal, for rows NOT already quarantined
    host_counts = {"mismatch": 0, "confirmed": 0, "unknown": 0}
    confirmed_pairs: set[tuple[int, str]] = set()  # (source id, article site) a person has already confirmed
    source_domains: dict[int, str | None] = {}  # source id -> domain, read once per batch
    already_quarantined = 0
    scanned = 0
    last_id = after_id

    def _classify_rows(rows) -> None:
        nonlocal scanned, already_quarantined, last_id
        if include_host_mismatch:
            rows = list(rows)
            # ONE query per batch for the sources it names (a source id with no row reads as unknown).
            wanted = sorted({r[7] for r in rows} - source_domains.keys())
            for i in range(0, len(wanted), _ID_SET_CHUNK):
                chunk = wanted[i : i + _ID_SET_CHUNK]
                found = dict(session.query(Source.id, Source.domain).filter(Source.id.in_(chunk)))
                source_domains.update({sid: found.get(sid) for sid in chunk})
            # The pairs a person has confirmed for these sources (R193): read per batch, never cached
            # across batches, so a confirmation made while the run is paused is seen on resume.
            batch_sources = sorted({r[7] for r in rows})
            confirmed_pairs.clear()
            for i in range(0, len(batch_sources), _ID_SET_CHUNK):
                chunk = batch_sources[i : i + _ID_SET_CHUNK]
                confirmed_pairs.update(
                    (int(sid), site)
                    for sid, site in session.query(
                        HostMismatchConfirmed.source_id, HostMismatchConfirmed.article_site
                    ).filter(HostMismatchConfirmed.source_id.in_(chunk))
                )
        for aid, url, wc, content, lang, detected, is_quarantined, *rest in rows:
            scanned += 1
            last_id = max(last_id, int(aid))
            if include_host_mismatch:
                host = check_host(url, source_domains.get(rest[0]))
                state = host.state
                if state == "mismatch" and (rest[0], host.article_site) in confirmed_pairs:
                    state = "confirmed"  # reviewed by a person: still reported, no longer to review
                if state != "same":
                    host_counts[state] += 1
                if state == "mismatch":
                    ids_by_reason.setdefault("host_mismatch", []).append(int(aid))
                elif state == "confirmed":
                    ids_by_reason.setdefault("host_confirmed", []).append(int(aid))
            signal = judge_one(
                url, wc, content, lang, detected,
                include_prose_gate=include_prose_gate, include_stubs=include_stubs, index_page_tiers=index_page_tiers,
            )
            if signal is not None:
                quarantined_ids.append(int(aid))
                by_reason[signal] = by_reason.get(signal, 0) + 1
                ids_by_reason.setdefault(signal, []).append(int(aid))
                if is_quarantined:
                    already_quarantined += 1  # idempotent: already stamped, never re-counted
                else:
                    to_write[int(aid)] = signal

    cols = (
        Article.id, Article.url, Article.word_count, Article.content,
        Article.language, Article.detected_language, Article.quarantined,
    ) + ((Article.source_id,) if include_host_mismatch else ())
    # Where the time goes, published beside the counts: reading the rows (the article text comes off
    # disk and, on an encrypted store, through decryption) versus judging them. The import's screening
    # took 3,396 s for 258,903 articles on a field run with no way to tell the two apart. The query
    # already buffers every row of a chunk, so reading them out first changes no memory high-water mark.
    read_s = 0.0
    classify_s = 0.0

    def _read_then_classify(q) -> None:
        nonlocal read_s, classify_s
        t0 = time.perf_counter()
        rows = q.all()
        t1 = time.perf_counter()
        _classify_rows(rows)
        read_s += t1 - t0
        classify_s += time.perf_counter() - t1

    if article_ids is not None:
        last_id = 0
        for i in range(0, len(article_ids), _ID_SET_CHUNK):
            chunk = article_ids[i : i + _ID_SET_CHUNK]
            _read_then_classify(
                session.query(*cols).filter(Article.id.in_(chunk)).order_by(Article.id)
            )
        done = True
    else:
        q = (
            session.query(*cols)
            .filter(Article.id > after_id)
            .order_by(Article.id)
            .limit(limit)
        )
        _read_then_classify(q)
        done = scanned < limit

    newly_written = 0
    released = 0
    bump_owed = False
    release = release_pending and write and article_ids is not None
    if write and (to_write or release):
        from src.analytics.corpus_epoch import bump_corpus_epoch
        from src.analytics.store import shift_keyword_counters_for_quarantine
        from src.database.writer import connection_first, write_lock

        now = datetime.now(UTC)
        # R101: the stamps, the keyword counters they move and the corpus epoch land in ONE commit under ONE hold of
        # the write gate. Only the newly stamped articles leave the counters (an already-quarantined one left them when
        # it was stamped). The epoch bump makes the keyword rollup rebuild without them: a stamp appends no mention row,
        # so the rollup's tail gate alone would never notice it. ``strict=True``: a bump that fails rolls the whole batch
        # back and raises, so no stamp lands while the rollup still counts its article.
        connection_first(session)
        with write_lock():
            try:
                stamped: list[int] = []
                # SET-BASED (row 408 PR 3): one guarded UPDATE per reason and chunk of at most _ID_SET_CHUNK ids, in place of one
                # statement per article (about 7 s of the 9.8 s screening of a junk-heavy 26k-article import on the bench). The
                # same guard, ``quarantined IS NOT 1`` under the gate, and the counters move only for the ids the UPDATE itself
                # RETURNS as changed -- never for the ids it was asked to change -- so a row another path stamped in between
                # leaves them alone, as the per-row form's rowcount did (Plan 2026-11-24).
                queued_before = _queued_among(session, article_ids or []) if release and defer_epoch_bump else set()
                for signal, chunk in _stamp_chunks(to_write):
                    stamped.extend(_stamp_chunk(session, chunk, signal, criteria_version, now))
                shift_keyword_counters_for_quarantine(session, stamped, quarantined=True)
                if release:
                    released = _release_pending(session, article_ids or [])
            except BaseException:
                session.rollback()
                raise
            if (stamped or released) and defer_epoch_bump and release and set(stamped) <= queued_before:
                session.commit()  # every stamp fell on a queued article: no build counted it, so the caller bumps once
                bump_owed = True
            elif stamped or released:
                bump_corpus_epoch(session, reason="quarantine", strict=True)  # commits the batch with the bump
            else:
                session.commit()  # nothing changed under the gate: nothing to subtract, no rebuild to force
        newly_written = len(stamped)

    return {
        "scanned": scanned,
        "quarantined": len(quarantined_ids),
        "quarantined_ids": quarantined_ids,
        "already_quarantined": already_quarantined,
        "newly_written": newly_written,
        "by_reason": by_reason,
        "last_id": last_id,
        "done": done,
        "write": write,
        "read_s": round(read_s, 3),
        "classify_s": round(classify_s, 3),
    } | ({"released": released, "epoch_bump_owed": bump_owed} if release else {}) | ({"ids_by_reason": ids_by_reason} if collect_ids else {}) | (
        {"host_mismatch": host_counts} if include_host_mismatch else {}
    )


def _close_quietly(session) -> None:
    """Close the worker's session; a failure to close is logged, never the run's outcome (row 177).

    The close runs after the run's final state is written. Raised from there, it used to turn a run
    that had finished its work into ``error`` (resumable, and shown to the user as failed) and write
    back the state file that a finished run had just cleared."""
    try:
        session.close()
    except Exception as exc:  # noqa: BLE001 - the work is done and recorded; only the close failed
        import logging

        from src.monitoring.secret_scrub import log_failure

        log_failure(logging.getLogger(__name__), "the quarantine job's database session did not close", exc,
                    level=logging.WARNING)


class QuarantineJobManager:
    """A pausable, resumable retroactive-quarantine job -- the SAME chassis shape as
    ``ReindexJobManager`` (state machine, worker thread, persisted cursor, batching, progress/ETA,
    pause/resume/cancel), for the NAV-SOUP SPECIMEN ruling's row-5 carry-over. ``write`` (default
    False, dry-run detection only) is fixed for the LIFETIME of one run -- a resume ALWAYS continues
    in the mode the run started in (persisted alongside the cursor), never silently flipping a
    dry-run into a real write or vice versa."""

    def __init__(self, *, state_path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state = "idle"  # idle|running|paused|done|error|cancelled
        self._cursor = 0  # after_id: the last article id scanned (resume point)
        self._total = 0  # total articles at start (for percent + ETA)
        self._done = 0  # articles scanned so far (for percent + ETA)
        self._done_at_start = 0  # _done when the current run began (honest run-rate ETA)
        self._tally: dict[str, int] = {}  # quarantined / by-reason / write counts
        self._samples: dict[str, list[int]] = {}  # signal -> up to SAMPLE_PER_SIGNAL article ids (ids only)
        self._index_page_tiers: frozenset[int] = frozenset()
        self._include_prose_gate = True  # the nav-soup gate over >= _ARTICLE_MIN_WORDS bodies
        self._include_stubs = False  # thin-body menu / subscriber-prompt stubs (opt-in)
        self._include_host_mismatch = False  # report-only count + sample (opt-in; never a quarantine signal)
        self._write = False  # dry-run by default; fixed for a run's lifetime, persisted across resumes
        self._error: str | None = None
        self._pool_timeout = False  # classified where it happens: a driver error keeps no words for a reader to find
        self._cancelled = False
        self._started_at: float | None = None
        self._session_factory: Callable[[], Any] | None = None  # test seam
        self._work_fn: Callable[..., dict[str, Any]] | None = None  # test seam
        self._state_path_override = state_path
        self._load_persisted()

    # -- persistence -------------------------------------------------------- #
    def _state_path(self) -> Path:
        if self._state_path_override is not None:
            return self._state_path_override
        from src.paths import data_dir

        return data_dir() / _STATE_FILE

    def _save(self) -> None:
        """Persist the resume cursor (best-effort; a write hiccup never breaks the job)."""
        try:
            p = self._state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({
                    "cursor": self._cursor, "total": self._total, "done": self._done,
                    "tally": self._tally, "state": self._state, "write": self._write,
                    "samples": self._samples,
                    # EVERY dimension of the run mode, not just write: a restart that
                    # restored only some of them would resume the same run under
                    # different criteria and report both halves under one run's name.
                    "include_prose_gate": self._include_prose_gate,
                    "include_stubs": self._include_stubs,
                    "include_host_mismatch": self._include_host_mismatch,
                    "index_page_tiers": sorted(self._index_page_tiers),
                }),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _clear_state(self) -> None:
        try:
            self._state_path().unlink(missing_ok=True)
        except OSError:
            pass

    def _load_persisted(self) -> None:
        """On first construction, restore an INTERRUPTED run as PAUSED (never silently lost) --
        same resume-on-restart guarantee as ``ReindexJobManager``."""
        try:
            d = json.loads(self._state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if d.get("state") not in ("running", "paused"):
            return
        self._cursor = max(0, int(d.get("cursor") or 0))
        self._total = max(0, int(d.get("total") or 0))
        self._done = max(0, int(d.get("done") or 0))
        self._tally = {str(k): int(v) for k, v in (d.get("tally") or {}).items()}
        self._samples = {
            str(k): [int(i) for i in v][:SAMPLE_PER_SIGNAL] for k, v in (d.get("samples") or {}).items()
        }
        self._write = bool(d.get("write", False))
        # Absent in a state file written before these were persisted: fall back to the
        # value that start() itself defaults to, so an older file resumes as it would have.
        self._include_prose_gate = bool(d.get("include_prose_gate", True))
        self._include_stubs = bool(d.get("include_stubs", False))
        self._include_host_mismatch = bool(d.get("include_host_mismatch", False))
        self._index_page_tiers = frozenset(int(x) for x in (d.get("index_page_tiers") or ()))
        self._state = "paused"

    # -- lifecycle ---------------------------------------------------------- #
    def _alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _count_articles(self, session_factory) -> int:
        try:
            from src.database.models import Article

            sess = (session_factory or _default_session)()
            try:
                return int(sess.query(Article.id).count())
            finally:
                sess.close()
        except Exception:  # noqa: BLE001 - a count hiccup must never stop the job
            return 0

    def _before_start(self) -> tuple:
        """Everything ``start()`` writes on the manager, as it is now: put back as one by ``_put_back`` when the worker cannot be started
        (row 865). Each field is written out, here and there; a test compares both with what ``start()`` assigns."""
        return (
            self._thread, self._cancelled, self._state, self._cursor, self._done, self._done_at_start, self._total, self._tally,
            self._samples, self._write, self._index_page_tiers, self._include_prose_gate, self._include_stubs,
            self._include_host_mismatch, self._error, self._pool_timeout, self._started_at, self._session_factory, self._work_fn,
        )

    def _put_back(self, saved: tuple) -> None:
        (
            self._thread, self._cancelled, self._state, self._cursor, self._done, self._done_at_start, self._total, self._tally,
            self._samples, self._write, self._index_page_tiers, self._include_prose_gate, self._include_stubs,
            self._include_host_mismatch, self._error, self._pool_timeout, self._started_at, self._session_factory, self._work_fn,
        ) = saved

    def start(
        self, *, _session_factory=None, _work_fn=None, _cursor: int = 0, _total: int = 0,
        _done: int = 0, write: bool = False,
        index_page_tiers: frozenset[int] | set[int] | None = None,
        include_prose_gate: bool = True,
        include_stubs: bool = False,
        include_host_mismatch: bool = False,
    ) -> dict:
        """Launch the worker. RuntimeError if already running. ``_work_fn`` overrides the default
        batch function (a test seam). ``write`` (default False, dry-run detection only) is fixed
        for this run's lifetime -- ``resume()`` always passes through the SAME mode the run
        started in, never a caller-supplied override, so a paused run can never silently resume
        in a different mode than it started. ``index_page_tiers`` (default None = off) is part of
        that same run-lifetime mode for exactly the same reason: it changes WHICH articles the run
        detects, so a resume that dropped it would silently narrow the scope mid-run and report
        the result under one run's name. ``include_prose_gate`` (default True = unchanged) is the
        third such dimension: it is a criterion INDEPENDENT of the URL-shape rules, firing only on
        bodies the word guard KEEPS, so switching it off is how an operator runs the URL-shape
        rules ALONE against a corpus whose long-body prose has not been measured."""
        with self._lock:
            if self._alive():
                raise RuntimeError("A quarantine job is already running.")
            # Row 865: what the job is now, to put back if the worker cannot be started (see the end of this block).
            before = self._before_start()
            was_stopped = self._stop.is_set()
            had_file = self._state_path().is_file()
            self._stop.clear()
            self._cancelled = False
            self._state = "running"
            self._cursor = max(0, _cursor)
            self._done = max(0, _done)
            self._done_at_start = self._done
            self._total = max(0, _total)
            if _cursor <= 0:
                self._tally = {}
                self._samples = {}
            # The caller supplies the mode explicitly every time: a genuinely fresh
            # external start passes the operator's own choice; resume() (below) always
            # passes through the PRESERVED mode of the run being resumed -- never
            # silently reset to the default, even when a paused/errored run's cursor
            # happens to still be 0.
            self._write = bool(write)
            self._index_page_tiers = frozenset(index_page_tiers or ())
            self._include_prose_gate = bool(include_prose_gate)
            self._include_stubs = bool(include_stubs)
            self._include_host_mismatch = bool(include_host_mismatch)
            self._error = None
            self._pool_timeout = False
            self._started_at = time.monotonic()
            self._session_factory = _session_factory
            self._work_fn = _work_fn
            if not self._total:
                self._total = self._count_articles(_session_factory)
            self._save()
            try:
                self._thread = threading.Thread(target=self._run, daemon=True, name="quarantine-job")
                self._thread.start()
            except Exception:  # not BaseException: an interrupt can land after the worker exists, and that run must stay "running"
                # Row 865: no worker runs (the interpreter answers "can't start new thread" when the process is out of them), so the job
                # must not say "running", in memory or in the state file. Left that way, pause and cancel reached no worker, resume()
                # refused it ("Nothing paused") and a new start began again at article 0. Everything is put back, the file included,
                # and the failure goes to the caller as it did.
                self._put_back(before)
                if was_stopped:
                    self._stop.set()
                if had_file:
                    self._save()  # the file describes the run that was there: written again from the fields just put back
                else:
                    self._clear_state()
                raise
            return self.status()

    def _run(self) -> None:
        try:
            work = self._work_fn or default_quarantine_candidates_batch
            session = (self._session_factory or _default_session)()
            try:
                with self._lock:
                    after = self._cursor
                    write = self._write
                    tiers = self._index_page_tiers
                    prose_gate = self._include_prose_gate
                    stubs = self._include_stubs
                    hosts = self._include_host_mismatch
                    self._save()
                while True:
                    if self._stop.is_set():
                        break
                    # Stand aside for an import (2026-08-11). This job had no awareness
                    # of the exclusive window at all -- another entry point added after
                    # the "gate every entry point" ruling, and so the one it missed. The
                    # wait is on the stop event, so pause/cancel stay instant while parked.
                    while not self._stop.is_set() and _import_owns_the_machine():
                        self._stop.wait(_EXCLUSIVE_POLL_S)
                    if self._stop.is_set():
                        break
                    with corpus_lease("quarantine"):
                        extra: dict[str, Any] = {"include_stubs": True} if stubs else {}
                        if hosts:
                            extra["include_host_mismatch"] = True
                        if work is default_quarantine_candidates_batch:
                            extra["collect_ids"] = True  # the sample; a test seam keeps its own signature
                        r = work(session, after_id=after, limit=_BATCH, write=write,
                                 index_page_tiers=tiers or None,
                                 include_prose_gate=prose_gate, **extra)
                    after = int(r["last_id"])
                    with self._lock:
                        self._tally["scanned"] = self._tally.get("scanned", 0) + int(r.get("scanned", 0))
                        self._tally["quarantined"] = self._tally.get("quarantined", 0) + int(
                            r.get("quarantined", 0)
                        )
                        self._tally["already_quarantined"] = self._tally.get(
                            "already_quarantined", 0
                        ) + int(r.get("already_quarantined", 0))
                        self._tally["newly_written"] = self._tally.get("newly_written", 0) + int(
                            r.get("newly_written", 0)
                        )
                        for sig, cnt in (r.get("by_reason") or {}).items():
                            self._tally[f"reason:{sig}"] = self._tally.get(f"reason:{sig}", 0) + int(cnt)
                        for key, cnt in (r.get("host_mismatch") or {}).items():
                            self._tally[f"host:{key}"] = self._tally.get(f"host:{key}", 0) + int(cnt)
                        self._samples = merge_samples(self._samples, r.get("ids_by_reason") or {})
                        self._done += int(r.get("scanned", 0))
                        self._cursor = after
                        self._save()
                    if r.get("done"):
                        break
                with self._lock:
                    if self._stop.is_set():
                        self._state = "cancelled" if self._cancelled else "paused"
                    else:
                        self._state = "done"
                    self._save()
                    if self._state in ("done", "cancelled"):
                        self._clear_state()
            finally:
                _close_quietly(session)
        except Exception as exc:  # noqa: BLE001 - surface the failure, never crash the thread
            from src.monitoring.engine_text import engine_text, is_pool_timeout

            with self._lock:
                self._state = "error"
                # served in the job status, on screen and in the release-run report: a database driver's error is its class only
                self._error = engine_text(exc)
                self._pool_timeout = is_pool_timeout(exc)
                self._save()

    def pause(self) -> None:
        self._stop.set()

    def resume(self) -> dict:
        # The lock is held from the state check THROUGH start() (it is re-entrant): with a gap between
        # them, two callers (this endpoint and the task manager's jobs endpoint both reach here) could
        # both read "paused" at one cursor, and the second would restart a run that had already moved
        # on, counting the same articles twice. Now the second sees the run no longer paused.
        with self._lock:
            if self._state not in ("paused", "error", "cancelled"):
                raise RuntimeError("Nothing paused to resume.")
            # No copy-back of the tally (or the sample) afterwards: start() keeps both when the cursor
            # is past 0, and a write-back of what was read earlier erased any chunk the worker merged.
            return self.start(
                _session_factory=self._session_factory, _work_fn=self._work_fn, _cursor=self._cursor,
                _total=self._total, _done=self._done,
                write=self._write,  # ALWAYS preserve the mode the paused run was in
                index_page_tiers=self._index_page_tiers,  # ...and every other part of that mode
                include_prose_gate=self._include_prose_gate, include_stubs=self._include_stubs,
                include_host_mismatch=self._include_host_mismatch,
            )

    def sample_ids(self) -> dict[str, list[int]]:
        """The sampled article ids per signal of the current run (a copy; ids only)."""
        with self._lock:
            return {k: list(v) for k, v in self._samples.items()}

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
        self._stop.set()
        if not self._alive():
            with self._lock:
                self._state = "cancelled"
                self._clear_state()

    def status(self) -> dict:
        with self._lock:
            total = self._total
            done = self._done
            eta_s = None
            recent = done - self._done_at_start
            if self._started_at is not None and recent > 0 and total and done < total:
                elapsed = max(0.001, time.monotonic() - self._started_at)
                rate = recent / elapsed
                if rate > 0:
                    eta_s = round((total - done) / rate)
            return {
                "state": self._state,
                "articles_total": total,
                "articles_done": done,
                "percent": round(100 * done / total, 1) if total else 0.0,
                "tally": dict(self._tally),
                "eta_seconds": eta_s,
                "error": self._error,
                "pool_timeout": self._pool_timeout,
                "running": self._alive(),
                "dry_run": not self._write,  # honest: reflects the ACTUAL mode this run is in
                # ...and WHICH CRITERIA it is in, for the same reason. Two runs that stamp
                # different populations otherwise look identical here and in the task
                # manager, so a tally could never be read back against the scope it was
                # agreed under.
                "include_prose_gate": self._include_prose_gate,
                "include_stubs": self._include_stubs,
                "include_host_mismatch": self._include_host_mismatch,
                "index_page_tiers": sorted(self._index_page_tiers),
            }


_manager: QuarantineJobManager | None = None


def get_quarantine_manager() -> QuarantineJobManager:
    """The module-level singleton (mirrors ``src.analytics.reindex_job.get_reindex_manager``),
    wired into ``/api/jobs`` (S3.2, 2026-07-23 field-feedback workflow). Starting a REAL WRITE
    run is still a deliberate per-call choice (``write=True``) -- the default stays dry-run/
    detection-only, per the brief's binding execution gate."""
    global _manager
    if _manager is None:
        _manager = QuarantineJobManager()
    return _manager
