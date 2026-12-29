"""Server-side import QUEUE: one exclusive window, per-item identity, immediate stop.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field remarks 2026-07-29, remark 2: importing a folder of six backups showed ONE
shared progress bar with no per-item identity, no true rate, no pause and no stop.
The cause was structural -- the sequencing lived in the BROWSER (``_uxImRun`` looped
over the discovered items, POSTing each in turn), so:

  * every item wrote into the same bar behind a constant "Corpus" prefix;
  * a page reload killed the sequencing (the item already on the server finished,
    the rest never started, and nothing anywhere recorded that);
  * Stop could not exist, because there was no server-side owner of "the run";
  * collection was paused and RESUMED around EACH item, re-opening between every
    backup the exact race the pause exists to close (ruling item 10: a multi-backup
    run is ONE import).

This module is that owner. It is deliberately a SEQUENCER, not a second engine: each
item still runs in the manager that already owns that kind of work (volume restore,
folder/large-data restore, newsletter import) or, for legacy archives, the same
staging+merge helpers the endpoint uses. So every proven code path, progress dict and
cancel wiring is reused verbatim; what is new is the run that spans them.

WHAT IS PERSISTED (``data_dir()/import_queue.json``): the item list, each item's
state, the cursor, and the timings. The PASSPHRASE is held in memory only and never
written -- a queue file is an ordinary file on the same disk as the encrypted corpus,
and writing the key beside the lock would defeat the at-rest encryption entirely.
That is why a run cannot survive a SERVER restart: on the next boot the file is read
back and reported honestly as interrupted, with its per-item outcomes intact, rather
than silently resumed with a passphrase we would have had to store to have.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.backup import (
    collector_exit,
    import_progress,
    restore_marker,
    runlog,
    swap_wait,
    writer_wait,
)
from src.monitoring import sentence, session_claim
from src.monitoring.secret_scrub import holding, log_failure, record_text, scrubbed, scrubbed_value
from src.paths import data_dir
from src.safety.process_owner import own_mark

_LOG = logging.getLogger(__name__)

_STATE_FILE = "import_queue.json"

# The kinds an import run can contain, in the order the scan surfaces them. The
# order matters: the corpus merge must land before the newsletter import, so the
# .eml articles are screened against the corpus the backups just contributed.
KINDS = ("corpus", "legacy", "blobs", "newsletters")

# --------------------------------------------------------------------------- #
#  The four stages of the import lifecycle (Q202 = a, Q203 = a, 2026-09-15)
# --------------------------------------------------------------------------- #
#: The lifecycle a corpus-bearing import walks, named once here so the UI never
#: invents a stage boundary of its own. The numbers are the ROW ORDER the dialog
#: draws; the labels live in the locales.
STAGE_VERIFY_STAGE = 1  # verify the artifact, reassemble it, stage a plaintext copy
STAGE_MERGE_SWAP = 2  # merge into a working copy, verify it, swap it in
STAGE_SEARCH_INDEX = 3  # the run's ONE FTS segment merge, after the last item
STAGE_REINDEX = 4  # the deferred per-article re-index, resumable across boots
STAGE_COUNT = 4

#: Kinds that walk stages 1 and 2. The others are real import work with their own
#: progress and they do NOT walk this lifecycle: a large-data restore is a file
#: copy and a newsletter import is an ingest, so neither has an artifact to verify,
#: a working copy to merge or a swap to commit. Their items keep their own rows and
#: report ``stage: None`` with a reason -- a fabricated stage would be worse than an
#: honest absence (Q221's lane hook rides this registry, not a hardcoded list).
STAGE_WALKING_KINDS = ("corpus", "legacy")

#: Phase name -> stage, for every phase the sub-jobs emit. Unlisted phases resolve
#: to ``None`` (see :func:`stage_for_phase`): an unknown phase is an honest gap, and
#: guessing a stage for it would move a row for a reason nobody measured.
_PHASE_STAGE: dict[str, int] = {
    # volume_job's own manager phases, before run_restore is entered
    "verifying": STAGE_VERIFY_STAGE,
    "reassembling": STAGE_VERIFY_STAGE,
    "prepare_staged": STAGE_VERIFY_STAGE,
    # run_restore's merge + commit stages (names via volume_job._stage_phase_name)
    "snapshot_working_copy": STAGE_MERGE_SWAP,
    "merging": STAGE_MERGE_SWAP,
    "verify": STAGE_MERGE_SWAP,
    "corpus_delta_before": STAGE_MERGE_SWAP,
    "pre_restore_snapshot": STAGE_MERGE_SWAP,
    "side_files_and_custody": STAGE_MERGE_SWAP,
    "report_json_write": STAGE_MERGE_SWAP,
    "swap": STAGE_MERGE_SWAP,
    # run_restore's post-swap housekeeping -- see _PHASE_STAGE_AMBIGUOUS below
    "corpus_delta_after": STAGE_MERGE_SWAP,
    "corpus_epoch_bump": STAGE_MERGE_SWAP,
    "event_mirror_refresh": STAGE_MERGE_SWAP,
    "keyword_counter_reconcile": STAGE_MERGE_SWAP,
    "quarantine_scan": STAGE_MERGE_SWAP,
    "work_induced_tally": STAGE_MERGE_SWAP,
    "prune_snapshots": STAGE_MERGE_SWAP,
    # the run's whole-file check of the live corpus, owed after a checkpoint checked only on the tables it wrote
    # (ImportQueueManager._check_owed_corpus, R827 R7(a)): the check stage 2's swap deferred to the run's end
    "checking_corpus": STAGE_MERGE_SWAP,
    # the run's own tail phase (ImportQueueManager._tune_after_run)
    "tuning": STAGE_SEARCH_INDEX,
    # the in-restore re-index, when it is NOT deferred (defer_reindex() False)
    "reindexing": STAGE_REINDEX,
}

#: The phases that genuinely STRADDLE two stages, recorded rather than resolved.
#: Each of these runs INSIDE run_restore -- so inside the item the dialog is drawing
#: under stage 2 -- but AFTER the atomic swap, i.e. after the thing stage 2 is named
#: for has already happened. Which stage owns them is not this slice's to decide
#: (`S04-02` §6), so nothing here rests on the answer: the stage ROWS count ITEM
#: STATES, which are unambiguous, and a live phase only ever supplies a LABEL. Filing
#: them under stage 2 is therefore a rendering position, never a claim.
_PHASE_STAGE_AMBIGUOUS: frozenset[str] = frozenset({
    "corpus_delta_after",
    "corpus_epoch_bump",
    "event_mirror_refresh",
    "keyword_counter_reconcile",
    "quarantine_scan",
    "work_induced_tally",
    "prune_snapshots",
})


#: Item states that count as having reached the corpus. ``skipped`` is here because a
#: skip means the backup was ALREADY merged (found by digest before staging), which is
#: the same fact as ``done`` for every stage row; ``staged`` is deliberately NOT, because
#: nothing has swapped it in. Kept beside ``_stage_rows`` and ``status``'s own
#: ``items_committed``, which must agree with it.
_PASSED_STATES: frozenset[str] = frozenset({"done", "skipped"})


def _refusal_of(summary: dict) -> str | None:
    """The refusal message in a finished restore's summary, or None.

    TWO SHAPES, because the two restore kinds hand their result back differently and a
    check that knew only one would leave the other silently wrong: the corpus path wraps
    ``run_restore``'s report in ``{"report": ..., "held": ...}`` (``volume_job``), while
    the legacy path returns the report ITSELF (``restore_legacy_path``). The legacy half
    has no group bookkeeping to catch it either, so there this is the only guard there is.

    Keyed on ``refused`` alone and never on ``committed``: a PREVIEW also returns
    ``committed: False``, and the queue has no preview path today -- but reading "not
    committed" as "refused" would make one wrong the day it does.
    """
    if not isinstance(summary, dict):
        return None
    for candidate in (summary, summary.get("report")):
        if isinstance(candidate, dict) and candidate.get("refused"):
            return str(candidate["refused"])
    return None


def _collector_exit_of(summary: object) -> dict | None:
    """The restore's own account of whether background collection had left the corpus when it was copied, or None.

    ``run_restore`` records ``collector_exit`` on a committing restore that owns the machine (``merge.py``,
    ``collector_exit.py``): ``confirmed`` True, False (a pass was still running when the copy was taken) or None (the
    scheduler could not be read). Absent when the restore had no copy to protect, which says nothing either way. The same
    TWO SHAPES as :func:`_refusal_of`: the corpus path wraps the report, the legacy path returns it."""
    if not isinstance(summary, dict):
        return None
    for candidate in (summary, summary.get("report")):
        if isinstance(candidate, dict) and isinstance(candidate.get("collector_exit"), dict):
            return candidate["collector_exit"]
    return None


def _restore_report_of(summary: object) -> dict | None:
    """The restore's own report inside a queue summary (the corpus path wraps it, the legacy path IS it), or None."""
    if not isinstance(summary, dict):
        return None
    inner = summary.get("report")
    return inner if isinstance(inner, dict) else summary


def _reaches_the_corpus(state: object, summary: object) -> bool:
    """Whether the copy this item's restore took is, or is on its way to being, the live corpus.

    Read from the restore's own report and not from the item's state alone, because the state is not the restore's
    verdict: ``_drive`` labels an item ``stopped`` whenever a Stop is set when the item returns, including one pressed
    AFTER the swap, whose report says ``committed``. So: a swapped (``committed``) restore counts whatever the state
    says; a ``staged`` item counts (its copy is the one the group's last item swaps in); a ``done`` item counts
    unless its report is a refusal; a refused, errored or discarded item changed nothing in the live file."""
    report = _restore_report_of(summary)
    refused = isinstance(report, dict) and bool(report.get("refused"))
    if state == "staged":
        return True
    if isinstance(report, dict) and report.get("committed") is True and not refused:
        return True
    return state == "done" and not refused


def _exit_unconfirmed(items: list[dict], live_answer: dict | None) -> bool:
    """True when a restore of this run that reaches the corpus copied it without having confirmed that collection had left.

    Two sources, because the answer exists long before the summary does: ``item["summary"]`` is written only after the
    merge, the verification and the swap, hours after the wait on a large import, so the item in flight is read from the
    wait's own published answer (``collector_exit.last_answer``) when that answer was made after the item began, and
    when it is not the answer of a Stop (a Stop during the wait means no copy was taken). Finished items are read from
    their summary when :func:`_reaches_the_corpus`."""
    for it in items:
        state = it.get("state")
        if state == "running" and it.get("summary") is None:
            began = it.get("started_at")
            fresh = live_answer is not None and isinstance(began, (int, float)) and live_answer.get("at", 0) >= began
            answer = live_answer if fresh and not live_answer.get("stopped") else None  # type: ignore[union-attr]
        elif _reaches_the_corpus(state, it.get("summary")):
            answer = _collector_exit_of(it.get("summary"))
        else:
            answer = None
        if answer is not None and answer.get("confirmed") is not True:
            return True
    return False


def _collection_note(state: str, exit_unconfirmed: bool, window_failed: bool, paused: bool, waiting: bool) -> str:
    """The sentences the status serves about the pause, built from the same facts the dialog reads and in the same order
    (it said "paused" whatever the run found, beside a dialog that had stopped saying so). Like the dialog: while the
    wait for a pass runs the pause is not claimed (it is being completed), the caveat about other background work is
    said once, and a run that is over is told nothing about work that is still running. Where the dialog says nothing
    (an idle queue, a finished run with nothing unconfirmed) the note states the rule in a tense that is true of any
    time, because it is served beside the status of a run that may not exist."""
    running = state == "running"
    other = " Other background work is not paused: what it, or you, saves to your corpus while the import runs can be lost." if running else ""
    parts: list[str] = []
    other_said = False
    if exit_unconfirmed:
        parts.append(
            "It could not be confirmed that background collection had stopped when the import copied your corpus, "
            "so what collection saved after that copy is not kept." + other
        )
        other_said = running
    elif window_failed:
        if running:
            parts.append(
                "Background collection could not be paused for this import, and other background work is not paused "
                "either: what they, or you, save to your corpus while the import runs can be lost."
            )
            other_said = True
        else:
            parts.append("Background collection could not be paused for that import.")
    elif running and paused and not waiting:
        parts.append("Background collection is paused for this whole import and resumes when it finishes." + other)
        other_said = True
    elif not running:
        parts.append("Background collection is paused only while an import is running, and resumes when it finishes.")
    if running and waiting:
        parts.append(
            "Waiting for background collection to finish what it is writing before your corpus is copied."
            + ("" if other_said else other)
        )
    return " ".join(parts)


def stage_for_phase(phase: str | None) -> int | None:
    """Which of the four stages ``phase`` belongs to, or ``None``.

    ``None`` means "this phase is not one of the four" -- an unknown phase name, a
    terminal marker (``done``/``cancelled``/``refused``), or a phase belonging to a
    kind that does not walk the lifecycle. Callers must render that as an absence,
    never as stage 1: the recorded ``.get(key, 0)`` family is exactly this defect,
    and a stage row that advanced on an unrecognised string would be a measurement
    nobody made.
    """
    if not phase:
        return None
    return _PHASE_STAGE.get(str(phase))


# --------------------------------------------------------------------------- #
#  The checkpoint interval K (the 2026-08-08 queue entry's item (b))
# --------------------------------------------------------------------------- #
#: The highest K this code will honour. Not a safety limit -- the mechanism is the
#: same at any K -- but a stated ceiling, because K is a DURABILITY choice and a
#: number nobody meant (a fat-fingered 500) should read as "never checkpoint", which
#: is not a thing anyone would ask for. Twenty-four is comfortably above the largest
#: queue the field has run (eighteen).
CHECKPOINT_K_MAX = 24
#: RULED 2026-09-15 (Q216 ⛔ = a): **K = 3**. Until then this was 1 -- the
#: pre-checkpoint behaviour, byte for byte -- because the trade is a DURABILITY
#: choice and the ledger recorded it as needing a ruling rather than a guess. The
#: ruling was given, so the default is the ruled number and the override paths are
#: unchanged (``OO_IMPORT_CHECKPOINT_K`` for one process,
#: ``AppSettings.import_checkpoint_k`` for a stored choice). What it costs is stated
#: where it is paid: see :func:`import_checkpoint_k` and the ``checkpoint.note`` the
#: status payload publishes, which the dialog shows.
CHECKPOINT_K_DEFAULT = 3


def import_checkpoint_k() -> int:
    """How many corpus backups share ONE verify + snapshot + swap.

    THE TRADE, in one paragraph, because this is the whole decision. Today (K = 1)
    every backup pays its own working-copy snapshot of the entire corpus, its own
    whole-file ``quick_check`` + ``foreign_key_check``, and its own atomic swap --
    on an eighteen-item queue that is eighteen copies of a growing multi-GB file and
    eighteen structural walks of it. At K > 1 the working copy is CARRIED across up
    to K consecutive backups and paid for once. What that buys in time it spends in
    durability: nothing is durable until a swap, so a kill, a Stop or a failure part
    way through a group discards every merge in it. At K = 1 a kill at item 12 keeps
    eleven; at K = 18 it loses twelve merges' CPU.

    THE DEFAULT IS 3, RULED 2026-09-15 (Q216 ⛔ = a). It was 1 -- the
    pre-checkpoint behaviour, byte for byte -- for as long as the trade was the
    maintainer's to make and the ledger recorded it as needing a ruling rather than
    a guess (CLAUDE.md open queue, 2026-08-08, item (b)). The ruling was given, so
    the number is theirs and not this code's. Setting it is one value:
    ``AppSettings.import_checkpoint_k``, or ``OO_IMPORT_CHECKPOINT_K`` for a run
    that should not touch stored settings; neither override is hidden, because the
    trade a K makes is one an operator is entitled to unmake.

    Resolution order is settings first, env second, so an operator's stored choice
    is authoritative and the env var stays what it is elsewhere in this module: an
    override for a single process. An unreadable or out-of-range value falls back to
    the default rather than to a guess -- the safe direction here is fewer items per
    checkpoint, never more.
    """
    raw = os.getenv("OO_IMPORT_CHECKPOINT_K", "").strip()
    if not raw:
        try:
            from src.config.app_settings import load_settings

            raw = str(load_settings().import_checkpoint_k)
        except Exception as exc:  # noqa: BLE001 - an unreadable setting is not a licence to guess
            log_failure(_LOG, "could not read import_checkpoint_k; using the default", exc, level=logging.DEBUG)
            return CHECKPOINT_K_DEFAULT
    try:
        k = int(raw)
    except ValueError:
        return CHECKPOINT_K_DEFAULT
    if k < 1 or k > CHECKPOINT_K_MAX:
        return CHECKPOINT_K_DEFAULT
    return k


def _journal_run_id(item: dict) -> str | None:
    """The run journal of a corpus item (row 824), as its restore named it in the summary; None when it has none."""
    summary = item.get("summary")
    rid = summary.get("journal_run_id") if isinstance(summary, dict) else None
    return rid if isinstance(rid, str) and rid else None


def _mark_journals_discarded(items: list[dict]) -> None:
    """Row 824: each item's own run journal says it was discarded (``runlog.mark_discarded``), with the item's cause and
    reason. Never raises: a journal that cannot be written never changes what the queue recorded."""
    if not items:
        return
    try:
        from src.backup.runlog import mark_discarded
        from src.monitoring import storage_events

        for it in items:
            interrupted = it.get("state") == "interrupted"
            # The storage-events record of the same run (this process's runs only; it carries no id across a restart).
            storage_events.run_settled(
                _journal_run_id(it),
                "interrupted" if interrupted else "discarded",
                why=str(it.get("discarded_cause") or "group-discarded"),
            )
            mark_discarded(
                _journal_run_id(it),
                why=str(it.get("discarded_cause") or "group-discarded"),
                # Row 850: handed over as it is; ``str()`` would lose where a reason written with ``said`` holds its values.
                reason=it.get("interrupted_reason" if interrupted else "discarded_reason") or "",
                outcome="interrupted" if interrupted else "discarded",
            )
    except Exception as exc:  # noqa: BLE001 - a record must never cost the run it records
        _LOG.warning("could not mark the discarded imports' journals (%s)", type(exc).__name__)


def _twins_of_discarded(items: list[dict]) -> list[tuple[dict, dict]]:
    """Row 825: ``(twin, held)`` for each item still "done" as SKIPPED because its backup was in the open checkpoint group,
    where the group's item that held that backup is "discarded" (or "interrupted" after a restart). The held item is the nearest corpus item BEFORE the twin
    whose summary says it was held with the same digest: the group the skip answered from is the one that held it then."""
    out: list[tuple[dict, dict]] = []
    for j, twin in enumerate(items):
        sm = twin.get("summary") if isinstance(twin, dict) else None
        if (
            not isinstance(sm, dict)
            or twin.get("state") != "done"
            or sm.get("skipped") != "already-merged"
            or not sm.get("in_open_checkpoint_group")
            or not sm.get("source_digest")
        ):
            continue
        for held in reversed(items[:j]):
            hs = held.get("summary") if isinstance(held, dict) else None
            if isinstance(hs, dict) and hs.get("held") and hs.get("source_digest") == sm["source_digest"]:
                if held.get("state") in ("discarded", "interrupted"):
                    out.append((twin, held))
                break
    return out


@dataclass
class _CheckpointGroup:
    """The working copy a K > 1 run carries across consecutive corpus items.

    It lives under ``data_dir()`` with the engine's own ``.restore-`` prefix, so the
    existing stale-staging janitor reclaims it if this process dies -- and, unlike a
    prefetched STAGING tree (the reason C3's prefetch is harder than it looks), the
    file it holds preserves the live corpus's at-rest state, so an orphan is
    encrypted whenever the corpus is and is not an at-rest hole.
    """

    dir: Path
    #: Ids of the items merged into ``working`` and not yet committed.
    item_ids: list[str] = field(default_factory=list)
    #: Their artifact digests, so a duplicate later in the SAME group is skipped
    #: rather than merged twice -- the live corpus cannot answer that question yet.
    digests: set[str] = field(default_factory=set)
    #: R729: the lane members of held items, merged into the live lanes when the group
    #: commits (``(item id, held_lanes)``), never before -- the corpus is not live until then.
    held_lanes: list[tuple[str, dict]] = field(default_factory=list)
    #: Row 825: items SKIPPED as already merged because their twin is in THIS group (``in_open_checkpoint_group``). Nothing
    #: of theirs is durable until the group commits, so a discard takes them with it rather than leaving them "done".
    twin_ids: list[str] = field(default_factory=list)

    @property
    def working(self) -> Path:
        return self.dir / "working.db"


def _new_group_dir() -> Path:
    """The group's folder: private like every restore staging (R829 B), a new name made atomically, mode 0700."""
    from src.backup.stream_backup import make_restore_staging

    return make_restore_staging(data_dir(), prefix=".restore-group-")


def _state_path() -> Path:
    return data_dir() / _STATE_FILE


# R795: what the start refuses with, one whole sentence per backup or group, translated whole by the page (ooServerText).
WRONG_PASSPHRASES = (
    "Wrong passphrase for {names}: each backup's first volume matches its list of volumes signed by this installation "
    "but does not open with the passphrase given. Nothing was started and nothing was changed on this computer; correct it and import again."
)
UNCHECKED_PASSPHRASE = (
    "Could not check the passphrase for {name}: its first volume does not open with the passphrase given, and the "
    "backup's list of volumes could not be authenticated ({reason}), so a wrong passphrase cannot be told apart from a "
    "changed backup. Nothing was started and nothing was changed on this computer."
)


#: Row 1231: bounds on the persisted left-out list read back from the queue file (a hand-edited file draws no wall of text).
_LEFT_OUT_MAX = 1000
_LEFT_OUT_LABEL_MAX = 300


#: Row 1250: what a left-out backup takes out of the run with it, besides its encrypted corpus (named in the run view).
_LEFT_OUT_WITH = ("large_data", "hf_models")


def _carried(raw: dict) -> list[str]:
    """Row 1250: the Hugging Face models a left-out backup carries are not placed when the person ticked them."""
    return ["hf_models"] if raw.get("place_hf_models") is True else []


def _same_dir_key(path: str) -> str:
    """Row 1250: one spelling for a folder, so a large-data item and the backup it belongs to compare as the same folder
    however each path was written (a trailing separator, ``..``, a link). Never raises: an unresolvable path keeps its own
    normalised spelling."""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.normpath(path))


def _left_out_owners(path: str, by_dir: dict[str, list[dict[str, Any]]], left_out: list[dict[str, Any]],
                     left_out_paths: list[str]) -> list[dict[str, Any]]:
    """Row 1250: the left-out backups whose folder ``path`` is, by spelling (``_same_dir_key``) or, failing that, by the
    folder's identity on disk (``os.path.samestat``, only where the file system numbers its files: a case-insensitive file system, a second link to it). Any error in the
    identity check reads as a different folder; the spelling check has already run."""
    owners = list(by_dir.get(_same_dir_key(path)) or ())
    if owners:
        return owners
    try:
        mine = os.stat(path)
    except (OSError, ValueError):
        return owners
    if not mine.st_ino:
        return owners  # a file system with no file numbers (st_ino 0) would make every folder on the volume "the same"
    for lo, lo_path in zip(left_out, left_out_paths, strict=True):
        try:
            if os.path.samestat(mine, os.stat(lo_path)):
                owners.append(lo)
        except (OSError, ValueError):
            continue
    return owners


#: Row 1246: the import report kind (and its outcome word) that names the backups a run left out.
LEFT_OUT_REPORT_KIND = "leftout"


def _left_out_for_status(raw: object, *, capped: bool = True) -> list[dict[str, Any]]:
    """Row 1231: the persisted ``left_out`` list, keeping only the four fields it is made of (row 1250 added "with"). Anything else reads as none,
    and a reason is kept only when it is one of the fixed R795 reasons (the file is read back as untrusted input).
    ``capped=False`` (row 1232, the live list at a run's start): every entry is kept, so the run names each backup it left out
    (R1108); only the labels are cut and made printable, as a reload reads them."""
    if not isinstance(raw, list):
        return []
    from src.backup.stream_backup import UNCHECKED_REASONS as known

    out: list[dict[str, Any]] = []
    for lo in raw:
        if isinstance(lo, dict) and lo.get("why") in ("wrong", "unchecked"):
            reason = lo.get("reason")
            if lo["why"] == "unchecked" and reason not in known:
                continue  # an unchecked entry is said with its reason; one this build does not know is not drawn
            if capped and len(out) >= _LEFT_OUT_MAX:
                break
            raw_with = lo.get("with")
            out.append({
                "label": "".join(c if c.isprintable() else " " for c in str(lo.get("label") or ""))[:_LEFT_OUT_LABEL_MAX],
                "why": lo["why"],
                "reason": reason if lo["why"] == "unchecked" else None,
                # row 1250: only the known names, once each, in a fixed order
                "with": [w for w in _LEFT_OUT_WITH if isinstance(raw_with, list) and w in raw_with],
            })
    return out


def prestage_enabled() -> bool:
    """Row 422 P1: stage the next corpus backup while this one merges. ``OO_IMPORT_PRESTAGE=0`` turns it off (each item
    then stages at its own turn, as before)."""
    return os.getenv("OO_IMPORT_PRESTAGE", "1").strip() != "0"


#: What the free-space refusal of a staging taken ahead calls it (the preflight's own sentence names the numbers).
PRESTAGE_WHAT = "staging of the next backup while this one merges"


@dataclass
class _Prestage:
    """The next corpus item's staging, taken while the item before it merges (row 422 P1).

    Owned by the queue until handed to the restore (``take``) or removed (``drop``); nothing else reads it. ``note`` is
    what the item's summary says about it: used, declined (with the preflight's words) or not taken."""

    item_id: str
    thread: threading.Thread | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    staged: Any = None
    note: dict[str, Any] = field(default_factory=dict)
    #: The backup folder's identity when it was staged: a folder whose contents changed by its turn is staged again.
    digest: str | None = None
    #: Guards ``staged`` and ``cancel`` together, so a staging is either published to the queue or removed by its worker.
    lock: threading.Lock = field(default_factory=threading.Lock)


@contextmanager
def jobs_paused_for_import() -> Iterator[None]:
    """Row 1110: the background jobs the app started by itself step aside for the WHOLE run (not only at each restore's writer check),
    so the import has the machine; their starts are held while it runs, and they start again when it ends, whichever way it ends (done,
    refused, failed, stopped, an exception), AFTER the run hands the re-index drain its start (the daily counts and the keyword-index heal
    defer to a running drain). Opened before the exclusive window, so a job that stands aside on its own when the window holds the
    machine (the Insights backlog) is recorded and started again with the others."""
    from src.jobs.background import pause_jobs_for_import, resume_jobs_after_import

    owner: threading.Thread | None = None
    try:
        owner = threading.current_thread()  # the run's own thread owns the pause: only this run's end closes it
        pause_jobs_for_import(_PAUSE_JOBS_S, owner=owner, should_stop=writer_wait.wait_policy())
        yield
    finally:
        if owner is not None:
            resume_jobs_after_import(owner)


def _wait_stopped_class() -> tuple[type[Exception], ...]:
    """Row 1110: the classes that end the RUN, not only the item, told by class, never by the text: a wait for other work ended by its
    Stop, a shutdown or a wipe, and a refusal for a job parked for the run's own window (it stays parked for the whole run)."""
    from src.backup.merge import ParkedWriterRefused, WaitStopped

    return (WaitStopped, ParkedWriterRefused)


def _parked_refused_class() -> type[Exception]:
    from src.backup.merge import ParkedWriterRefused

    return ParkedWriterRefused


#: Row 1110: how long the run's start waits for the app's own background jobs to reach their next safe point (the restore's writer
#: check waits again, and an import waits rather than fails for one that takes longer).
_PAUSE_JOBS_S = 2.0


class ImportQueueManager:
    """ONE import run at a time. Items are executed in order; the run owns a single
    exclusive collection window spanning all of them (ruling item 10)."""

    def __init__(self, state_path: Path | None = None) -> None:
        self._claim: Any = None  # row 619: the restore claim a running queue holds (src/backup/restore_claim.py)
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state_path = state_path
        self._state = "idle"  # idle|running|done|error|stopped|interrupted
        self._items: list[dict[str, Any]] = []
        self._cursor = -1  # index of the item currently running
        self._thrown_away: list[str] = []  # row 1822: the backups that went with a group's copy, to come again by themselves
        self._started_at: float | None = None
        self._ended_at: float | None = None
        self._passphrase: str = ""  # memory only, never persisted
        # The run's default key for an encrypted DATABASE inside a backup (the store passphrase of the instance that made
        # it), and each item's own keys when it differs from the run's: memory only, never persisted, never in an item
        # dict (the items ARE persisted), dropped with the backup passphrase the moment the run ends.
        self._corpus_passphrase: str = ""
        self._item_keys: dict[str, tuple[str, str]] = {}
        # Row 1231: the backups this run LEFT OUT at its start because their passphrase does not open them, each
        # ``{"label", "why": "wrong" | "unchecked", "reason"}`` (the backup's name and the fixed reason, never a key). Persisted
        # with the run so the dialog still names them after a reload.
        self._left_out: list[dict[str, Any]] = []
        self._collection_paused = False
        # True when the exclusive window could not be established for the run in flight: collection was NOT paused, so the
        # dialog says that instead of staying silent (the case where the risk is largest).
        self._collection_window_failed = False
        # What the post-run tuning pass actually did ({"fts", "planner"} bools), or None
        # while a run is still going -- reported, never assumed to have succeeded.
        self._tuned: dict[str, bool] | None = None
        # Whether that pass has RUN, which is a different question from what it achieved:
        # it is the last STAGE of the run, so progress is not complete until it is over,
        # whether it succeeded or not (`_tuned` reports which). Skipped after a Stop, so a
        # stopped run correctly never reaches its own end.
        self._tuning_done = False
        # R827 R7(a): the whole-file check owed after an activation that was checked only on the tables it wrote
        # (None = nothing owed this run; else {"state": "ok" | "failed" | "unchecked", ...}). Persisted with the run.
        self._corpus_check: dict[str, Any] | None = None
        #: Row 428 (R843): the live corpus file's (st_dev, st_ino) when a whole-file check passed on it during this run --
        #: after a whole-file-checked activation, or the owed check passing. None until one does. Not persisted.
        self._checked_whole_ident: tuple[int, int] | None = None
        #: The safety copies' last serial (``own_net.current_seq``) read together with ``_checked_whole_ident``: the mark
        #: covers no copy made after the check passed.
        self._checked_whole_seq: int | None = None
        # R833: the run's own safety copy (removed or kept, and why) and the copies left in the data folder by count and size.
        self._safety_copies: dict[str, Any] | None = None
        # Whether the item in flight is the run's last activation (R7(a)); True = the whole-file check.
        self._final_activation = True
        # THIS RUN's identity, stamped on every import report the run leaves behind so a
        # multi-backup import can be read back as ONE import (the "Last import" line
        # sums its reports). Random, never derived from anything the run imported.
        self._run_id: str | None = None
        # Live progress of the sub-job currently in flight (mirrored, never authored).
        self._live: dict[str, Any] | None = None
        # (run, the highest step count its status has shown): the count never goes back (row 1663).
        self._steps_shown: tuple[Any, int] = (None, 0)
        # (journal run, its size, the finished import nearest to that size), for the current backup only (row 1663).
        self._past_import: tuple[str, int, dict[str, Any] | None] | None = None
        # THE CHECKPOINT GROUP (K > 1). None whenever no working copy is being
        # carried, which at the default K = 1 is always -- so every attribute below
        # is inert on the shipped default and the run is byte-identical to before.
        self._group: _CheckpointGroup | None = None
        self._group_guard: Any = None
        #: The K this RUN resolved, captured once at its start rather than read per
        #: item -- an operator changing the setting mid-run must not split a group.
        self._checkpoint_k: int = CHECKPOINT_K_DEFAULT
        #: Row 1110: ``stop_all_count`` when the run began (set again by ``_wait_ender`` at each run's start).
        from src.jobs.background import stop_all_count

        self._stop_all_at_run: int = stop_all_count()
        self._run_ender: Callable[[], bool] | None = None
        # Row 422 P1: the next corpus item's staging, taken under this item's merge (None = none in flight).
        self._prestage: _Prestage | None = None
        self._load_persisted()

    # -- persistence -------------------------------------------------------- #
    def _path(self) -> Path:
        return self._state_path or _state_path()

    def _save(self) -> None:
        """Best-effort. A queue file that cannot be written must never break the
        import it is only describing (the standing crash-journal lesson: a sidecar
        added for resilience must not become a second point of failure)."""
        try:
            payload = {
                "state": self._state,
                "items": self._items,
                "cursor": self._cursor,
                "started_at": self._started_at,
                "ended_at": self._ended_at,
                # Stage 3's outcome travels with the rest of the run (2026-09-26, I10):
                # memory-only, a restart turned a search-index merge that had RUN into
                # "not started". Optional keys: a file written before them still loads.
                "tuning_done": self._tuning_done,
                "tuned": self._tuned,
                "corpus_check": self._corpus_check,
                "safety_copies": self._safety_copies,
                "run_id": self._run_id,
                "left_out": self._left_out,
                # Whose run it is (row 1336): another server starting on this folder leaves a live one's queue alone
                "owner": own_mark(),
            }
            p = self._path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, p)
        except Exception as exc:  # noqa: BLE001 - never break an import over its own log
            log_failure(_LOG, "could not persist the import queue state", exc, *self._secrets(), level=logging.WARNING)

    def _load_persisted(self) -> None:
        try:
            raw = json.loads(self._path().read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - absent/corrupt is simply "no previous run"
            return
        if not isinstance(raw, dict):
            return
        items = raw.get("items")
        if not isinstance(items, list):
            return
        if raw.get("state") == "running" and session_claim.runs_elsewhere(raw.get("owner")):
            # Row 1336: another server on this folder is running that import now. It did not "die mid-run", and its journals are not to be marked.
            _LOG.warning("another running server is importing on this data folder; its queue is left alone")
            return
        self._items = items
        self._cursor = int(raw.get("cursor", -1) or -1)
        self._started_at = raw.get("started_at")
        self._ended_at = raw.get("ended_at")
        run_id = raw.get("run_id")
        self._run_id = run_id if isinstance(run_id, str) else None
        tuned = raw.get("tuned")
        self._tuned = (
            {str(k): bool(v) for k, v in tuned.items()} if isinstance(tuned, dict) else None
        )
        raw_tuning_done = raw.get("tuning_done")
        sc = raw.get("safety_copies")
        self._safety_copies = sc if isinstance(sc, dict) else None
        self._left_out = _left_out_for_status(raw.get("left_out"))
        cc = raw.get("corpus_check")
        self._corpus_check = (
            _corpus_check_for_status(cc) if isinstance(cc, dict) and cc.get("state") in ("ok", "failed", "unchecked") else None
        )
        state = str(raw.get("state") or "idle")
        # EVERY ITEM HAD RECORDED ITS OWN OUTCOME (2026-09-26, I4). Each item's final
        # state is saved in its own ``finally`` before the next one starts, and stage 3
        # (``_tune_after_run``) runs only after the last of them -- so a file still
        # saying "running" with no item running, queued or staged is a run that died in
        # its TAIL: the search-index merge, or the one save after it. Everything it
        # imported is already in the corpus, and "Safe to close" had said so. Reading it
        # back as "interrupted -- start it again" asked the operator to redo an import
        # that had landed, and contradicted the statement they had acted on.
        unfinished = any(
            it.get("state") in ("running", "queued", "staged")
            for it in self._items
            if isinstance(it, dict)
        )
        if state == "running" and self._items and not unfinished:
            # The verdict the run's own last save would have written (``_drive``'s
            # tail), from the same item states. Stage 3 did not finish, and the payload
            # says so rather than calling it done.
            any_error = any(isinstance(it, dict) and it.get("state") == "error" for it in self._items)
            self._state = "error" if any_error else "done"
            self._tuning_done = False
        elif state == "running":
            # The process died mid-run (or was restarted). Say so: the passphrase
            # was never stored, so this cannot be resumed -- reporting it as still
            # "running" would be a bar that never moves again.
            self._state = "interrupted"
            for it in self._items:
                if it.get("state") == "running":
                    it["state"] = "interrupted"
                    # Row 836: an item killed while running its OWN swap path may have landed: the swap is an atomic,
                    # durable rename (``merge._replace_live_corpus``) and the queue file is not saved again until the
                    # item returns, so a kill after the rename and before that save reads back as "running". Nothing on
                    # disk here tells the two apart (the stage reached is not saved mid-item), so it is said as
                    # undecided, like a staged item below. A HELD item (``commits_itself`` False) never swaps and stays
                    # a plain interruption; an item from a file written before the flag is undecided too.
                    if it.get("kind") in STAGE_WALKING_KINDS and it.get("commits_itself") is not False:
                        it["interrupted_reason"] = (
                            "the app stopped while this backup was being merged and written to your corpus, before the "
                            "result was recorded, so whether the save landed cannot be told from here — importing it "
                            "again is safe, a backup already in your corpus is recognised and skipped"
                        )
                        it["discarded_cause"] = "app-stopped-before-commit-recorded"
        else:
            self._state = state
            # A file written before ``tuning_done`` was persisted: a run recorded as
            # "done" or "error" reached its tail (the flag is set in
            # ``_tune_after_run``'s ``finally``, before that save), and a stopped one
            # skipped it. Anything else is a run that never got there.
            self._tuning_done = (
                raw_tuning_done
                if isinstance(raw_tuning_done, bool)
                else state in ("done", "error")
            )
        # A STAGED item is one whose merge landed in a working copy that was never
        # recorded as swapped in. Leaving it "staged" would show it as work in flight
        # forever, and calling it "done" would claim an import that may never have
        # reached the corpus. It is discarded, by name.
        #
        # WHAT THIS MAY NOT ASSERT (adversarial pass, 2026-09-16). There is a window
        # where the swap ALREADY LANDED and the commit was simply never recorded: the
        # rename is atomic and durable (`merge._replace_live_corpus`), but several more
        # stages run inside the same call, then the status has to travel back up through
        # volume_job and the queue's 0.4 s poll before `_commit_group` flips these items
        # to "done" and saves. A kill anywhere in there leaves exactly this state on
        # disk. The old wording -- "which the app did not survive to commit" -- stated
        # the failure as a certainty, so durably imported work could be reported as lost,
        # which is the direction that costs trust the most. It now says what is actually
        # known (no commit was RECORDED) and what follows (re-importing is safe, because
        # `find_completed_import` reads the live corpus by digest before staging anything
        # and skips a backup already merged).
        #
        # A future session CAN resolve it rather than decline to: the digest is already
        # persisted on the item (`summary.source_digest`). Not done here because reading
        # the live corpus during `_load_persisted` means a DB read at manager
        # construction, which on an encrypted corpus happens before the store is
        # unlocked -- a design change, not the wiring this slice may do.
        #
        # Row 824 (privacy and data read): so the item is "interrupted", the word a killed run's own item already carries,
        # and NOT "discarded": "discarded" claims a loss this code just said it cannot decide. Its journal says the same.
        marked: list[dict] = []
        for it in self._items:
            if it.get("state") == "staged":
                it["state"] = "interrupted"
                it["interrupted_reason"] = (
                    "merged into this run's working copy; the app stopped before it "
                    "recorded a commit, so whether the save landed cannot be told from "
                    "here — importing it again is safe, a backup already in your corpus "
                    "is recognised and skipped"
                )
                it["discarded_cause"] = "commit-not-recorded"
                marked.append(it)
        # Row 825: a twin skipped because its backup was in a group that was discarded during the run (by a build that left
        # the twin "done") or is undecidable after the restart (above) goes the same way as the item that held its backup:
        # the same state, reason and cause.
        for twin, held in _twins_of_discarded(self._items):
            twin["state"] = held["state"]
            for k in ("discarded_reason", "interrupted_reason"):
                if held.get(k):
                    twin[k] = held[k]
            twin["discarded_cause"] = held.get("discarded_cause") or "group-discarded"
            marked.append(twin)
        # The run journals said "ok"/"skipped-already-merged" for these (row 824). Once per journal: a journal already
        # marked is left as it is, so a second load writes nothing.
        _mark_journals_discarded(marked)

    # -- lifecycle ---------------------------------------------------------- #
    def start(self, items: list[dict], *, passphrase: str = "", corpus_passphrase: str = "") -> dict:
        """Queue ``items`` and begin. Each item is ``{kind, path, label?}`` plus any
        kind-specific keys (``categories`` for blobs). Raises RuntimeError if a run
        is already in flight, ValueError if the list is empty or malformed.

        ``passphrase`` and ``corpus_passphrase`` are the run's DEFAULT keys: the backup's own, and the store passphrase of
        the instance that made it (only needed when it differs from this instance's and from the backup's). An item may
        carry its own ``passphrase`` / ``corpus_passphrase``, which win over the defaults for that item alone, so one run
        can import backups locked with different passphrases while the common case is typed once. Every key is held in
        memory only: it is taken OUT of the item before the item is stored, never written to the queue file, and
        scrubbed from every record the run writes."""
        with self._lock:
            # A second start while a run is in flight is told so first (409), never a pre-flight's words about the store or the
            # backups (row 328 review); the check under the lock below stays the one that decides.
            if self._state == "running" and self._thread is not None and self._thread.is_alive():
                raise RuntimeError("An import is already running.")
        # Row 619 (R907): another restore in THIS process is told so before the pre-flights below (which read every backup and run
        # a key derivation per passphrase), never a "wrong passphrase" first and BUSY on the retry. The claim taken further down
        # stays the one that decides, and the only one that sees another process.
        from src.backup import restore_claim

        if restore_claim.held():
            raise restore_claim.RestoreBusy()
        self._refuse_a_store_no_restore_may_enter(items)
        self._refuse_unreadable_backup_manifests(items)
        # Row 1231: a backup whose passphrase does not open it is LEFT OUT of the run, by name and with the reason, and the
        # others start; the whole start is refused only when no backup would be left to import.
        items, left_out = self._leave_out_wrong_backup_passphrases(items, passphrase)
        with self._lock:
            if self._state == "running" and self._thread is not None and self._thread.is_alive():
                raise RuntimeError("An import is already running.")
            if self._thread is not None:
                self._thread.join(timeout=5)
                self._thread = None
            queued: list[dict[str, Any]] = []
            item_keys: dict[str, tuple[str, str]] = {}
            for i, raw in enumerate(items or []):
                kind = str(raw.get("kind") or "")
                if kind not in KINDS:
                    raise ValueError(sentence.said("unknown import kind {kind!r}", kind=kind))
                path = str(raw.get("path") or "")
                if not path:
                    raise ValueError(sentence.said("item {i} has no path", i=i))
                own = (str(raw.get("passphrase") or ""), str(raw.get("corpus_passphrase") or ""))
                if any(own):
                    item_keys[f"{i}-{kind}"] = own
                queued.append({
                    "id": f"{i}-{kind}",
                    "kind": kind,
                    "path": path,
                    "label": str(raw.get("label") or Path(path).name or kind),
                    "categories": list(raw.get("categories") or []),
                    # The two restore options that used to live only on
                    # /v2/restore/* (Q214 = a). Defaults reproduce today's queue
                    # behaviour exactly, so an existing caller is byte-identical.
                    "allow_unverified": bool(raw.get("allow_unverified") or False),
                    "include_newsletters": bool(
                        True if raw.get("include_newsletters") is None
                        else raw.get("include_newsletters")
                    ),
                    # The Q701-note per-import answer. THREE-STATE on purpose: None
                    # means the operator did not choose for this import, which falls
                    # back to their first-launch answer. Coercing it to a bool here
                    # would turn "did not choose" into "chose False" and silently
                    # discard a history they had already said to trust.
                    "trust_fetch_history": (
                        None if raw.get("trust_fetch_history") is None
                        else bool(raw.get("trust_fetch_history"))
                    ),
                    # R787: only an explicit True (the person ticked the models, the folder shown)
                    # places the Hugging Face models an artifact carries.
                    "place_hf_models": raw.get("place_hf_models") is True,
                    # Row 1085 (R1041): the sample-checked carry, only on an explicit True.
                    "sample_checked_carry": raw.get("sample_checked_carry") is True,
                    "state": "queued",
                    "started_at": None,
                    "ended_at": None,
                    "error": None,
                    "summary": None,
                    # The furthest of the four stages this item has been OBSERVED in
                    # (:meth:`_note_stage`). ``None`` until a phase is recognised --
                    # never 0 and never 1, because "not seen yet" and "in stage 1"
                    # are different facts and only one of them is a measurement.
                    "stage_reached": None,
                })
            if not queued:
                raise ValueError("nothing to import")
            # Row 619 (R907): the whole run holds the restore claim, so no other restore into this data folder (this process or
            # another) runs beside it; its items run under it (``_run``). Taken last, after every check that can refuse, and
            # given back when the run ends or below when its worker cannot start. A run already in flight was refused above in
            # its own words.
            from src.backup import restore_claim

            self._claim = restore_claim.claim("import-queue")
            # What this start overwrites, for a start that cannot make its worker thread (below).
            before = (
                self._state, self._items, self._cursor, self._started_at, self._ended_at,
                self._tuning_done, self._tuned, self._collection_window_failed, self._run_id, self._corpus_check,
                self._safety_copies, self._left_out,
            )
            self._stop.clear()
            self._items = queued
            self._tuning_done = False
            self._tuned = None
            self._corpus_check = None
            self._checked_whole_ident = None
            self._checked_whole_seq = None
            self._safety_copies = None
            self._collection_window_failed = False
            self._run_id = secrets.token_hex(6)
            self._cursor = -1
            self._passphrase = passphrase or ""
            self._corpus_passphrase = corpus_passphrase or ""
            self._item_keys = item_keys
            # row 1232: labels cut and made printable as a reload reads them; every entry kept live (R1108: each one named),
            # while a reload still bounds the persisted list (_LEFT_OUT_MAX)
            self._left_out = _left_out_for_status(left_out, capped=False)
            self._started_at = time.time()
            self._ended_at = None
            self._state = "running"
            self._save()
            self._thread = threading.Thread(target=self._run, daemon=True, name="import-queue")
            try:
                self._thread.start()
            except Exception:
                # ``Thread.start()`` raises RuntimeError ("can't start new thread") when the process or the machine is out of threads,
                # and then no worker runs. The queue was already saved as "running": left alone, the dialog shows a run that never
                # began, a restart reads it back as "interrupted", and the next start joins the thread that was never started (above),
                # which raises, so every later import is refused until the process restarts. The run it had before is put back, saved
                # again, and the error goes on. Items that never began are not left as "skipped" (``items_committed`` counts those).
                # Only an ``Exception`` is taken (R393): an interrupt that lands while ``start()`` waits for the new thread to report in
                # leaves the OS thread created and about to run the worker, and putting the old run back would let a second start run a
                # second worker beside it. The passphrase was kept for the run and is dropped here the way a run's end drops it.
                self._thread = None
                (
                    self._state, self._items, self._cursor, self._started_at, self._ended_at,
                    self._tuning_done, self._tuned, self._collection_window_failed, self._run_id, self._corpus_check,
                    self._safety_copies, self._left_out,
                ) = before
                self._drop_keys()
                self._save()
                self._give_back_claim()
                raise
            self._persist_left_out_report(len(queued))
            return self.status()

    @staticmethod
    def _refuse_a_store_no_restore_may_enter(items: list[dict]) -> None:
        """Refuse the start, before anything runs, when every restore in it would be refused by the live store (row 328).

        A corpus that a country-code migration left half done (R788), or whose migration state cannot be read, refuses
        each restore when it runs (row 1110: a writer the restore may not stop, or an export, no longer refuses the start: the
        run waits for it before each restore): after the
        collection pause, item by item, and a refusal inside a checkpoint group discards the merges the group still holds.
        Asked here in ``run_restore``'s order, half-migrated first, with the same helpers and their fixed words. A job the
        restore may stop (the re-index drain) is left running: the run stops it itself, and stopped here it would stay
        stopped for the whole run. Asked only when an item will restore (a backup to merge, or a legacy file); the run
        asks again at every restore, so a store that changes after this still refuses there. The whole start is refused, also
        the blobs and newsletters listed beside the restores: nothing is started, and the person imports again once the
        store is free. The journal read waits up to 30 s for a store another program holds, as the restore's own does."""
        from src.backup.merge import (
            HalfMigratedStoreRefused,
            refuse_half_migrated_store,
        )

        if not any(
            raw.get("kind") == "legacy"
            or (
                raw.get("kind") == "corpus" and raw.get("path")
                and (raw.get("force") or not ImportQueueManager._already_merged(str(raw["path"])))
            )
            for raw in items or []
        ):
            return
        try:
            refuse_half_migrated_store()
        except HalfMigratedStoreRefused as refused:
            raise ValueError(str(refused)) from None
        # Row 1110: a background job writing to the corpus (or an export) no longer refuses the start: the run WAITS for it before each
        # restore and goes on by itself when it ends (``_wait_for_writers``), and the jobs the app started pause for the import. Except a
        # job that itself waits while an import holds the machine (the summary and translation queue): the run would refuse for it by
        # name mid-run, so the start refuses now, as R659 did, before anything runs.
        from src.backup.merge import window_parking_refusal

        parking = window_parking_refusal()
        if parking:
            raise ValueError(parking)

    @staticmethod
    def _refuse_unreadable_backup_manifests(items: list[dict]) -> None:
        """Refuse the start, before anything runs, when a backup's manifest is one the restore always refuses (row 97).

        A manifest that lists a volume twice, points at a link or names an unsafe path can never import, with any
        passphrase. Inside a run it fails that backup and discards the backups staged in the same checkpoint group,
        which is many minutes each on a large import. Here it costs a manifest read and a stat per volume, and the
        message names each such backup and why, so the run can be started again without it. The large data of a folder
        backup is asked the same (row 1489)."""
        from src.backup.folder_backup import folder_manifest_refusal
        from src.backup.stream_backup import backup_manifest_refusal

        refused = []
        for raw in items or []:
            kind = raw.get("kind")
            if kind not in ("corpus", "blobs") or not raw.get("path"):
                continue
            if kind == "corpus" and not raw.get("force") and ImportQueueManager._already_merged(str(raw["path"])):
                continue  # the run skips it without reading it (volume_job's already-merged answer), so it cannot stop the start
            refusal = backup_manifest_refusal if kind == "corpus" else folder_manifest_refusal
            reason = refusal(str(raw["path"]))
            if reason:
                # Row 850: the backup's name is a value; the refusal's words are judged by the mask, with their own values.
                refused.append(
                    sentence.said(
                        "{named} ({reason})",
                        named=raw.get("label") or Path(str(raw.get("path"))).name,
                        reason=sentence.judged(reason),
                    )
                )
        if refused:
            raise ValueError(
                sentence.said(
                    "These backups cannot be imported: {refused}. Nothing was started; remove them from "
                    "the list and import again.",
                    refused=sentence.joined("; ", refused),
                )
            )

    @staticmethod
    def _already_merged(path: str) -> bool:
        """True when the run will skip this backup as already merged, the answer ``volume_job`` gives before it reads anything: a
        committed import of the same artifact whose living sources are not still owed (R729). Any doubt answers False, so the
        manifest is checked: "cannot tell" is never "already done"."""
        try:
            from src.backup.lane_merge import lanes_pending
            from src.backup.merge import artifact_source_digest, find_completed_import

            digest = artifact_source_digest(path)
            return bool(digest) and find_completed_import(digest) is not None and not lanes_pending(digest)
        except Exception:  # noqa: BLE001 - an unanswerable question is a "no": the manifest is checked as for any other item
            return False

    @staticmethod
    def _leave_out_wrong_backup_passphrases(items: list[dict], passphrase: str) -> tuple[list[dict], list[dict[str, Any]]]:
        """Leave out of the run, before anything starts, every backup whose passphrase does not open it (row 1231).

        Returns ``(items to run, left out)``. A run of many backups commits them in groups (``import_checkpoint_k``): one
        backup failing on a typo in its own passphrase would discard the work of the backups staged with it, which is many
        minutes per backup on a large import, so each backup's key is checked first, at well under a second each (one key
        derivation and one chunk; the volume is hashed only when the chunk does not open). Two answers leave a backup out
        (``backup_passphrase_check``): a passphrase that is certainly wrong, and one that does not open a first volume whose
        list of volumes cannot be authenticated (R795: the reason is named, never called a wrong passphrase). Either way the
        restore could not have read it with that passphrase, so leaving it out loses nothing, and nothing of it is read past
        that first volume or imported. Its own keys are never kept. A set that cannot be read is left to the restore, which
        says what is wrong with it.

        Until row 1231 one such backup refused the whole start, so a batch with one forgotten passphrase imported nothing.
        The start is still refused, in the same words as before, when no backup at all (a volume backup or a single-file
        one, not one skipped as already merged) would be left to import: large data or newsletters alone are not started in
        place of the backups the person chose, which they would then have to sort out by hand."""
        from src.backup.stream_backup import UNCHECKED_REASONS, backup_passphrase_check

        kept: list[dict] = []
        left_out: list[dict[str, Any]] = []
        left_out_paths: list[str] = []  # row 1250: the folders of the backups left out
        # Whether a backup the run will really restore is left: a single-file backup, or a volume backup that is not skipped
        # as already merged. A batch whose other backups are all left out beside one already in your corpus imports no backup.
        restores = False
        for raw in items or []:
            if raw.get("kind") == "legacy":
                restores = True
            if raw.get("kind") != "corpus" or not raw.get("path"):
                kept.append(raw)
                continue
            if not raw.get("force") and ImportQueueManager._already_merged(str(raw["path"])):
                kept.append(raw)  # skipped as already merged and never opened, so an old passphrase for it cannot leave it out
                continue
            verdict, reason = backup_passphrase_check(str(raw["path"]), str(raw.get("passphrase") or passphrase or ""))
            # one line per name: a folder name's own line breaks or control characters never start a line of their own
            name = "".join(c if c.isprintable() else " " for c in str(raw.get("label") or Path(str(raw.get("path"))).name))
            if verdict == "wrong":
                left_out.append({"label": name, "why": "wrong", "reason": None, "with": _carried(raw)})
                left_out_paths.append(str(raw["path"]))
            elif verdict == "unchecked" and reason in UNCHECKED_REASONS:
                # only a fixed R795 reason, the one set a reload keeps (``_left_out_for_status``), so the list never shrinks
                left_out.append({"label": name, "why": "unchecked", "reason": str(reason), "with": _carried(raw)})
                left_out_paths.append(str(raw["path"]))
            elif verdict == "unchecked" and reason:
                # A reason this build does not know (none today: ``backup_passphrase_check`` answers only those): refused whole
                # in the old words, as before row 1231, never let into the run, where its restore would refuse mid-group.
                raise ValueError(sentence.said(UNCHECKED_PASSPHRASE, name=name, reason=sentence.judged(reason)))
            else:
                kept.append(raw)
                restores = True
        if left_out:
            # Row 1250 (R1114): nothing of a left-out backup is imported. The large data of its own folder is part of it, so
            # every large-data item rooted there is left out with it and named with it ("with"); large data rooted anywhere
            # else goes ahead. The Hugging Face models the backup carries are placed by its own item, so they are left out
            # with it already; a tick that asked for them is named too.
            by_dir: dict[str, list[dict[str, Any]]] = {}
            for lo, lo_path in zip(left_out, left_out_paths, strict=True):
                by_dir.setdefault(_same_dir_key(lo_path), []).append(lo)
            still: list[dict] = []
            for it in kept:
                owners = _left_out_owners(str(it["path"]), by_dir, left_out, left_out_paths) \
                    if it.get("kind") == "blobs" and it.get("path") else None
                if owners:
                    for lo in owners:
                        if "large_data" not in lo["with"]:
                            lo["with"].append("large_data")
                    continue
                still.append(it)
            kept = still
        if left_out and not restores:
            # Nothing the person chose to restore would be left: refuse the whole start, as before row 1231, one whole
            # sentence per line so the page translates every line on its own.
            wrong = [lo["label"] for lo in left_out if lo["why"] == "wrong"]
            lines = [WRONG_PASSPHRASES.format(names=", ".join(wrong))] if wrong else []
            lines.extend(
                UNCHECKED_PASSPHRASE.format(name=lo["label"], reason=lo["reason"]) for lo in left_out if lo["why"] == "unchecked"
            )
            raise ValueError("\n".join(lines))
        if left_out:
            _LOG.info("import run: %d backup(s) left out because their passphrase does not open them", len(left_out))
        return kept, left_out

    def stop(self) -> None:
        """Stop the run IMMEDIATELY (ruling item 15). The item in flight is cancelled
        through its own manager -- which, for a restore, aborts free and complete
        before the atomic swap and stops the resumable re-index after it -- and every
        item still queued is marked cancelled rather than silently skipped."""
        self._stop.set()
        for cancel in (self._cancel_volume, self._cancel_folder, self._cancel_newsletters):
            try:
                cancel()
            except Exception as exc:  # noqa: BLE001 - one manager's refusal must not block the others
                log_failure(_LOG, "cancelling a sub-job during import stop failed", exc, *self._secrets(), level=logging.WARNING)

    # -- sub-manager seams (overridable in tests) ---------------------------- #
    def _cancel_volume(self) -> None:
        from src.backup.volume_job import get_volume_manager

        get_volume_manager().cancel()

    def _cancel_folder(self) -> None:
        from src.backup.folder_backup import get_folder_manager

        get_folder_manager().cancel()

    def _cancel_newsletters(self) -> None:
        from src.ingest.import_job import get_import_manager

        get_import_manager().cancel()

    # -- the run ------------------------------------------------------------ #
    def _give_back_claim(self) -> None:
        """Row 619: give the run's restore claim back (idempotent; nothing when none is held)."""
        claimed, self._claim = getattr(self, "_claim", None), None
        if claimed is not None:
            claimed.release()

    @restore_marker.marked  # R712: an export refuses to start or resume while the queue runs
    def _run(self) -> None:
        from src.backup import restore_claim

        # Row 619: this run's identity. Its end gives back the claim early (``_drive``), so a new start on this manager can begin
        # while this thread still closes the exclusive window; the ``finally`` below then touches only what is still its own,
        # never the next run's claim or keys.
        with self._lock:
            mine = self._run_id
        try:
            # row 111: the run's keys are held while it runs, so a third-party logger's record is scrubbed of them too.
            # Row 619: the items' restores are this run's own, so they run under its claim.
            # Row 1110: a restore of this run waits for blocking background work instead of refusing, until the run's Stop, a
            # shutdown or a wipe (``stop_all_jobs``) ends the wait.
            with (
                holding(*self._secrets()),
                restore_claim.acting_under(getattr(self, "_claim", None)),
                writer_wait.waiting_allowed(self._wait_ender()),
                jobs_paused_for_import(),
            ):
                self._run_with_keys()
        finally:
            # Whatever way the run ends, an error escaping it included, the keys go with it, and the claim.
            with self._lock:
                if self._run_id == mine:
                    self._drop_keys()
                    self._give_back_claim()

    def _run_with_keys(self) -> None:
        # ONE exclusive window for the WHOLE queue (ruling item 10): collection goes
        # down once here and comes back up once at the end, instead of flapping
        # between every backup. The per-item restore's own pause nests inside this
        # and becomes a no-op -- including, crucially, its resume.
        from src.scheduler.runner import exclusive_window

        # ``drove`` is set BEFORE the call, not after: the fallback below exists for
        # the case where the WINDOW could not be established, and must never re-run an
        # import that already started. (A first cut called _drive() from the except
        # block, which would have run the whole import TWICE if _drive itself raised.)
        drove = False
        mark: tuple[str, int | None] | None = None
        try:
            with exclusive_window():
                with self._lock:
                    self._collection_paused = True
                drove = True
                mark = self._drive()
        except Exception as exc:  # noqa: BLE001 - the pause is a courtesy, never load-bearing
            log_failure(_LOG, "the exclusive window for the import failed", exc, *self._secrets(), level=logging.WARNING)
            if not drove:
                with self._lock:
                    self._collection_window_failed = True
        finally:
            with self._lock:
                self._collection_paused = False
        if not drove:
            # The pause is a throughput courtesy; the import is the point. A scheduler
            # that refused to stop must not cost the user their import.
            mark = self._drive()
        self._note_safety_copy_mark(mark)

        # THE ONLY THING THAT STARTS THE DRAIN FOR A QUEUED RUN. Each item's own
        # hand-off correctly declines while the window is open -- a parallel re-index
        # after item 1 would compete with items 2..n for the machine the window exists
        # to reserve. Something therefore has to start it once the window is gone, or
        # a multi-backup import would end with the whole backlog sitting untouched
        # until somebody noticed the caveat and clicked, which is "deferred but lost"
        # wearing a different hat. Best-effort: it must never turn a completed import
        # into a reported failure.
        try:
            from src.backup.volume_job import start_reindex_drain

            started, detail = start_reindex_drain()
            _LOG.info(
                "post-import re-index drain %s",
                "started" if started else f"not started ({detail})",
            )
        except Exception as exc:  # noqa: BLE001
            log_failure(_LOG, "could not start the post-import re-index drain", exc, *self._secrets(), level=logging.WARNING)

    def _in_order(self, ended: Callable[[], bool]) -> Iterator[tuple[int, dict, bool]]:
        """The run's items in their order, as ``(index, item, alone)``. Row 1822 (R1279): one bad backup never costs the others. When a
        group's shared copy was thrown away, its other backups come again at once, ``alone``: each brings itself into the library, so
        nothing can cost them twice. So does a backup whose checkpoint was refused with others in the copy: the check reads the whole
        copy, so the fault may be theirs. A copy (twin) comes again after the backup it copies, and is skipped if that one made it. After a
        Stop, or once the run is ending, nothing comes again."""
        for idx, item in enumerate(self._items):
            if item.get("kind") != "corpus" and self._group is not None and not ended():
                # The hold decision leaves no group open here, but for a later backup that reads otherwise now than it did then. This
                # item changes the library itself, or needs it open for saves, and a later backup would put the group's older copy
                # over what it wrote.
                self._discard_group("another kind of import came before this group of backups reached a checkpoint", why="run-ended-before-checkpoint")
                yield from self._once_more(ended)
            yield idx, item, False
            yield from self._once_more(ended)
        if self._group is not None and not ended():
            self._discard_group("the run ended before this group of backups reached a checkpoint", why="run-ended-before-checkpoint")
            yield from self._once_more(ended)

    def _once_more(self, ended: Callable[[], bool]) -> Iterator[tuple[int, dict, bool]]:
        with self._lock:
            ids, self._thrown_away = self._thrown_away, []
        for idx, item in enumerate(self._items):
            if ended():
                return
            if item.get("id") in ids and item.get("state") in ("discarded", "error"):
                yield idx, item, True

    def _drive(self) -> tuple[str, int | None] | None:
        """Walk the queue. Separated from :meth:`_run` so the exclusive window is a
        plain ``with`` block -- the courtesy pause must never be able to skip the
        import it was only meant to make faster."""
        with self._lock:
            self._checkpoint_k = import_checkpoint_k()
            self._thrown_away = []
        # Row 498 (R861 d): an item whose own job was paused or stopped from OUTSIDE the queue (the task manager's folder-backup
        # or newsletter row) finished only part of its work. The run stops at it, as a Stop would, and never reads "done".
        halted = False
        refused_halt = False  # row 1110: the run ended on a refusal (a job parked for its window), not a Stop: it reads "error"

        def ending() -> bool:
            return self._stop.is_set() or halted or self._stopped_all_since_run()

        try:
            for idx, item, alone in self._in_order(ending):
                if self._stop.is_set() or halted or (alone and ending()):
                    break
                # OUTSIDE the per-item try, so a fault here would abort the whole
                # run with the item still "queued". Today nothing in _decide_hold
                # can raise -- the lookahead already catches around its own digest
                # read and DB query, and the rest is list slicing -- so this guards
                # nothing that exists, which is exactly why it is written down
                # rather than assumed: the decision is a THROUGHPUT choice and must
                # never be able to cost an import, and False is today's behaviour.
                try:
                    hold = not alone and self._decide_hold(idx, item)
                except Exception as exc:  # noqa: BLE001
                    # The queue holds the run's passphrase, so every record it writes about a failure is written
                    # with it taken out, where the text is made (``log_failure``, ``scrubbed``).
                    log_failure(
                        _LOG,
                        f"the checkpoint hold decision for {item.get('id')} failed; committing this item on its own",
                        exc,
                        *self._secrets(),
                        level=logging.WARNING,
                    )
                    hold = False
                # Read by _run_corpus (an attribute, not a parameter: _run_item's signature is the tests' seam).
                self._final_activation = self._is_final_activation(idx, item, hold)
                if item.get("kind") != "blobs":
                    # R843: an item that may write the corpus voids an earlier whole-file check; only a check after the
                    # last such write counts (a corpus item's own full-checked commit, or the owed check, sets it again).
                    self._checked_whole_ident = None
                    self._checked_whole_seq = None
                with self._lock:
                    self._cursor = idx
                    item["state"] = "running"
                    if alone:  # row 1822: nothing of the first time is said of this one
                        for said_before in ("discarded_reason", "discarded_cause"):
                            item.pop(said_before, None)
                        item["ended_at"] = item["error"] = item["summary"] = None
                    item["started_at"] = time.time()
                    # Row 836: whether this item's own restore ends in a swap of the live corpus (False: a HELD item, whose
                    # merge stays in the working copy, ``merge.run_restore`` returns before its commit path). Saved with
                    # the "running" state, so a restart can tell a kill that cannot have changed the corpus from one that may.
                    # Row 1110: False while it waits for other work (nothing is merged or swapped then); set after the wait.
                    item["commits_itself"] = False
                    self._save()
                lost: tuple[Any, bool, str] | None = None
                try:
                    self._wait_for_writers(item)  # row 1110: wait, never fail, for work the operator started
                    if not hold:
                        with self._lock:
                            item["commits_itself"] = True
                            self._save()
                    summary = self._run_item(item, hold=hold)
                    state = "stopped" if self._stop.is_set() else "done"
                    if summary.get("paused_part_way") and state == "done":
                        # Row 498: partly done, the rest waits for a click on that job's own Resume; never retried here.
                        state = "stopped"
                        halted = True
                    if summary.get("held"):
                        # NOT "done": the merge landed in a working copy nothing has
                        # swapped in yet, so calling it imported would claim a corpus
                        # change that has not happened.
                        state = "staged"
                    refusal = _refusal_of(summary)
                    if refusal and state == "done":
                        # NOT "done" either, and for the same reason one level down: a
                        # post-merge verification REFUSAL returns normally (it is a
                        # well-formed answer, not a crash), so every layer above it read
                        # "the job finished" as "the import worked". run_restore sets
                        # `refused` and `committed: False` and returns; volume_job records
                        # state "done" with `held` FALSE, because a refused report returns
                        # BEFORE the hold_after_merge branch that would have set it; and
                        # this loop then wrote "done" for a backup whose rows never
                        # touched the corpus. In a K-group it inverted the whole picture
                        # -- _after_item discards the group, so the two GOOD backups read
                        # "discarded" beside the corrupt one reading "done", and an
                        # operator trusting that label could delete the only copy of the
                        # one backup that actually failed.
                        state = "error"
                    # The refusal and the report are the engine's own text and are saved to the
                    # queue file, so they go through the same scrub as a raised failure's.
                    safe_summary = self._scrubbed(summary)
                    with self._lock:
                        item["state"] = state
                        item["summary"] = safe_summary
                        if refusal and state == "error":
                            item["error"] = self._failure_text(refusal)
                    # OUTSIDE the item's own verdict. Every path in _after_item is
                    # already non-raising (rmtree ignores errors, _save swallows, the
                    # staging guard is wrapped), but it sits inside the try that
                    # decides whether this item FAILED -- so a bookkeeping fault would
                    # relabel a successful import as an error, which is the one thing
                    # a group's bookkeeping must never be able to say. If it does
                    # fault, the run's own finally still discards whatever is open.
                    try:
                        self._after_item(item, summary)
                    except Exception as exc:  # noqa: BLE001
                        log_failure(
                            _LOG,
                            f"checkpoint-group bookkeeping failed after item {item.get('id')}",
                            exc,
                            *self._secrets(),
                            level=logging.WARNING,
                        )
                except Exception as exc:  # noqa: BLE001 - one bad item must not lose the rest
                    # A Stop pressed mid-merge unwinds the item through an exception (the
                    # merge is interrupted wherever it stood), which is not the backup
                    # failing: it reads "stopped", as a Stop between items already did
                    # (R68, 2026-09-29). The exception text is kept on the item, and the
                    # group is discarded exactly as for a failure -- a half-merged copy
                    # is unsafe whatever interrupted it.
                    stopped_here = self._stop.is_set()
                    if issubclass(type(exc), _wait_stopped_class()) or self._stopped_all_since_run():
                        # Row 1110: a wait ended by a Stop, a shutdown or a wipe ends the run, never the next item; so does any failure
                        # after a shutdown or a wipe began (a wait inside a volume restore reaches here as that restore's error), and a
                        # refusal for a job parked for the run's window (it stays parked for the whole run), which reads "error".
                        halted = True
                        refused_halt = refused_halt or issubclass(type(exc), _parked_refused_class())
                    # What the item raised is the item's error (served by the status route and persisted in
                    # ``import_queue.json``) and a log record. A single-file restore raises the route layer's own
                    # ``HTTPException``, whose text can name the exception that caused it, and the queue is the
                    # recorder of that text, so it is taken out of the passphrase here, where the text is made.
                    said = record_text(exc, *self._secrets(), typed=False, limit=self._FAILURE_TEXT_KEEP)  # scrubbed, THEN cut
                    if stopped_here:
                        _LOG.info("import item %s stopped mid-merge: %s", item.get("id"), said)
                    else:
                        log_failure(_LOG, f"import item {item.get('id')} failed", exc, *self._secrets())
                    with self._lock:
                        item["state"] = "stopped" if stopped_here else "error"
                        item["error"] = said
                    # A failure ANYWHERE in an item that had an open group taints the
                    # group: windowed merge steps commit mid-merge, so the working
                    # copy may carry a half-merged artifact, and a half-merged copy
                    # must never become the live corpus. Discarding is the only safe
                    # answer, and it costs the group's other merges -- which is the
                    # durability half of the K trade, stated where it is paid.
                    # The reason says WHAT stopped the item (its own text: a memory refusal
                    # before staging is not a half-merged copy, and "could not be trusted"
                    # would say it was), and that the group's earlier backups were not
                    # written to the corpus and merge again next time. Every discarded item
                    # of the group carries it.
                    # Row 850: the backup's name is a value, said as one; the failure's words are judged by the mask as
                    # before, and keep their own values when the failure was raised with them.
                    named = item.get("label") or item.get("id")
                    lost = (named, stopped_here, said)
                finally:
                    with self._lock:
                        item["ended_at"] = time.time()
                        self._save()
                # Outside the ``except``: what is logged while a failure is being handled carries that failure's own text with it.
                if lost is not None:
                    named, stopped_here, said = lost
                    if self._group_landed():  # it failed after the switch: "NOT written to your corpus" would be false
                        self._commit_group(committed_by=item)
                        continue
                    self._discard_group(
                        sentence.said(
                            "the import of {named} was stopped, so the shared working copy was thrown away and the "
                            "backups merged into it before this one were NOT written to your corpus; "
                            "importing them again is safe",
                            named=named,
                        )
                        if stopped_here
                        else sentence.said(
                            "the import of {named} failed ({failure}), so the shared working copy was thrown away and "
                            "the backups merged into it before this one were NOT written to your corpus; "
                            "importing them again is safe",
                            named=named,
                            failure=sentence.judged(said),
                        ),
                        why="group-item-stopped" if stopped_here else "group-item-failed",
                    )
        finally:
            # A staging taken ahead for an item that did not run (a Stop, or an error that ended the run) goes first. It
            # never raises past here: the group discard and the owed check below must run whatever it does.
            try:
                self._drop_prestage("the run ended before the backup it was staged for ran")
            except Exception as exc:  # noqa: BLE001 - see above; the boot sweep removes what is left
                log_failure(_LOG, "removing a staging taken ahead failed", exc, *self._secrets(), level=logging.WARNING)
            # A group still open here never reached a checkpoint (a Stop, or a queue
            # whose remaining corpus items all turned out to be already merged). It
            # is discarded rather than committed: committing would mean running the
            # whole-file verification and the swap from a path that has no artifact
            # to check the merge against, and a silent nothing-happened would be
            # worse than either.
            self._discard_group(
                "the run ended before this group of backups reached a checkpoint",
                why="run-ended-before-checkpoint",
            )
            # R830 stop rule (2): the last activation was an intermediate checkpoint checked only on the tables it wrote
            # (a Stop, or a later item that never committed), so the whole-file check runs now, on the live corpus,
            # before the run can end -- a Stop waits for it. A failure or an unfinished check never ends as "done".
            # In this ``finally`` so an exception escaping the loop still runs it (it never raises).
            corpus_check = self._check_owed_corpus()
        # R833 (row 426): before anything else of the run writes to the corpus, the run's own safety copy goes when no item
        # reached its swap (the corpus confirmed unchanged), and the copies left in the data folder are counted.
        self._settle_safety_copy()
        if corpus_check is None or corpus_check.get("state") == "ok":
            self._tune_after_run()
        # Row 428 (R835 (b), R843): a run that completes AND whose corpus was checked whole frees the copies made up to the
        # check for a removal by hand. "done" alone is never taken as "checked": the mark moves only on positive evidence for
        # THE SAME FILE STATE (_corpus_checked_whole); otherwise the copies stay held and say the corpus has not been checked
        # whole since they were made. The serial is the one read when the check passed (verified), or now (unchecked): a
        # copy made later is never covered. Decided HERE, while the state is still "running" so start() cannot reset this
        # run's evidence, and RETURNED (never left on the instance for a new run to clear); ``_run_with_keys`` writes it
        # once the exclusive window has closed. (``_tune_after_run`` above writes in place, same (dev, inode): an
        # optimize, not a change of content, so the evidence stands.)
        if _corpus_checked_whole(self._checked_whole_ident) and self._checked_whole_seq is not None:
            decided: tuple[str, int | None] = ("verified", self._checked_whole_seq)
        else:
            decided = ("unchecked", _current_copy_seq())
        with self._lock:
            stopped = self._stop.is_set() or (halted and not refused_halt)
            for it in self._items:
                if it["state"] == "queued":
                    # Explicitly cancelled, never left looking "still to come" --
                    # a queued item after a stop would read as work still pending.
                    it["state"] = "cancelled" if stopped else "skipped"
            any_error = any(it["state"] == "error" for it in self._items) or (
                corpus_check is not None and corpus_check.get("state") != "ok"
            )
            # A whole-file check that failed or did not finish outranks a Stop: "stopped" would hide it.
            owed_failed = corpus_check is not None and corpus_check.get("state") != "ok"
            self._state = "error" if owed_failed else ("stopped" if stopped else ("error" if any_error else "done"))
            self._cursor = -1
            self._ended_at = time.time()
            self._drop_keys()  # drop the keys the moment the run ends
            # Row 619: and the restore claim, in the same step as the end the page reads: nothing after this writes a restore (the
            # exclusive window's close only resumes collection, counted, and may wait minutes on a pass winding down), so a restore
            # started once the run says it ended is never refused by it. ``_run``'s ``finally`` gives it back on every other way out.
            # Row 1110: no restore of this run is left: a restore that comes while this thread still closes the window takes the
            # pause over and refuses rather than waits. Before the claim goes, so no restore can come in between.
            writer_wait.give_back(self._run_ender)
            from src.jobs.background import release_import_pause

            release_import_pause(threading.current_thread())
            self._give_back_claim()
            self._save()
            completed = self._state == "done"
        return decided if completed else None

    def _note_checked_whole(self) -> None:
        """R843: a whole-file check just passed on the live corpus: keep its file identity and the safety copies' serial
        read now. An unreadable serial or identity is no evidence."""
        ident, seq = _live_corpus_identity(), _current_copy_seq()
        if ident is None or seq is None:
            ident = seq = None
        self._checked_whole_ident, self._checked_whole_seq = ident, seq

    def _note_safety_copy_mark(self, mark: tuple[str, int | None] | None) -> None:
        """Write the safety-copy mark the run's end decided (row 428, R843). Never raises: an unwritten mark only keeps the
        copies held."""
        if mark is None:
            return
        try:
            from src.backup import own_net

            kind, covers = mark
            if kind == "verified":
                own_net.note_run_verified(covers)
            else:
                own_net.note_run_unchecked(covers)
        except Exception as exc:  # noqa: BLE001 - the copies stay held
            log_failure(_LOG, "could not note the safety-copy mark after the import", exc, level=logging.WARNING)

    def _check_owed_corpus(self, *, at_start: bool = False) -> dict[str, Any] | None:
        """Run the whole-file check an unverified activation owes (R827 R7(a); R830 stop rules (2) and (3)).

        Returns None when nothing is owed. Not stoppable by the queue's Stop: the ruling makes the Stop wait for it,
        because a run must never end with an activation nobody checked whole. Never raises."""
        from src.backup.merge import check_live_after_scoped_activation, unverified_activation

        try:
            if unverified_activation() is None:
                return None
        except Exception:  # noqa: BLE001 - the check below reads it again and says what it found
            pass
        live = {"phase": "checking_corpus", "own_the_machine": True, "detail": "checking the whole corpus file"}
        with self._lock:
            if not at_start:
                self._cursor = -1
            if not at_start or self._state != "running":
                self._live = live
        # At start, the check gives way to an import started meanwhile (security read, 2026-11-24): it is interrupted and
        # says "unchecked", the record stays, and that run's own end runs the check on the file it leaves live.
        should_stop = self._a_run_started if at_start else None
        try:
            got = check_live_after_scoped_activation(should_stop=should_stop)
        except Exception as exc:  # noqa: BLE001 - documented never to raise; an unread result is not a pass
            log_failure(_LOG, "the whole-file check of the corpus after the import failed to run", exc, *self._secrets())
            got = {"state": "unchecked", "reason": "not-finished"}
        finally:
            with self._lock:
                if self._live is live:
                    self._live = None
        if got.get("state") == "none":
            return None
        got = _corpus_check_for_status(got)
        if not at_start and got.get("state") == "ok":
            # R843: the check passed on the file live now (it refuses as "superseded" when the file it read was replaced)
            self._note_checked_whole()
        with self._lock:
            if at_start and (self._state == "running" or got.get("reason") == "superseded"):
                # the run's own end reports the check; and a check superseded by a newer activation is no verdict on the
                # corpus now live, so it never overwrites a status (final-head read, 2026-11-24)
                return got
            self._corpus_check = got
            self._save()
        return got

    def _a_run_started(self) -> bool:
        with self._lock:
            return self._state == "running"

    def check_owed_at_start(self) -> None:
        """R830 stop rule (3): a process stopped after an intermediate activation and before its whole-file check.
        The next start runs that check once, here, unless a run is in flight (its own end runs it). Never raises."""
        with self._lock:
            if self._state == "running":
                return
        got = self._check_owed_corpus(at_start=True)
        if got is not None and got.get("state") != "ok" and got.get("reason") != "superseded":
            with self._lock:
                if self._state != "running":
                    self._state = "error"
                    self._save()

    def _settle_safety_copy(self) -> None:
        try:
            from src.backup.merge import settle_run_safety_copy

            got = settle_run_safety_copy()
        except Exception as exc:  # noqa: BLE001 - a copy that is not settled is kept, never a failed import
            log_failure(_LOG, "could not settle the run's safety copy", exc, *self._secrets(), level=logging.WARNING)
            return
        with self._lock:
            self._safety_copies = got
            self._save()

    def _tune_after_run(self) -> None:
        """ONE post-bulk tuning pass for the whole run (import-speed fix 2026-07-30).

        ``verify_copy`` used to run a full FTS5 ``'rebuild'`` on every item, which
        incidentally left the search index as one merged segment. That rebuild is gone
        (it re-read every article's text through the codec to redo work the sync
        triggers had already done), so the segment churn a bulk import causes now needs
        the operation that actually addresses it: ``optimize_after_bulk`` -- an FTS5
        ``'optimize'`` (merge the segments, no article content re-read) plus a
        ``PRAGMA optimize`` refresh of the planner statistics after the big
        ``keyword_mentions`` churn, which the restore path never did at all.

        HERE rather than inside the restore, and once rather than per item: this is the
        one place that knows a run has ENDED, and running it per item would put back a
        per-item index-scaled cost in the middle of the very queue this fix is for.

        SKIPPED after a Stop: ruling item 15 makes Stop IMMEDIATE, and an FTS segment
        merge over a large index is minutes of work the user just asked to end. The
        committed items keep their (unmerged, entirely correct) index entries; the next
        run's pass -- or the standalone re-index job's -- merges them.

        Best-effort and never fatal, exactly like the tuning pass's other two callers:
        a failed optimisation must not turn a completed set of committed, additive
        imports into a failed run."""
        if self._stop.is_set():
            return
        # SAID, not silent. An FTS5 segment merge over a large index is minutes of
        # single-threaded work, and it happens after the LAST item finishes -- so
        # without this the run would sit at "running" with no item in flight and the
        # last item's numbers frozen on screen, which reads as a hang (the exact class
        # of defect the post-merge re-index used to be before it got its own phase).
        # No percentage and no ETA: SQLite reports neither for 'optimize', and inventing
        # one would be the fabricated-progress this project refuses.
        with self._lock:
            self._cursor = -1
            self._live = {
                "phase": "tuning",
                "own_the_machine": True,
                "detail": "merging the search index after the import",
            }
        try:
            from src.database.fts import optimize_after_bulk
            from src.database.session import session_scope

            with session_scope() as session:
                self._tuned = optimize_after_bulk(session, should_stop=self._stop.is_set)
        except Exception as exc:  # noqa: BLE001 - tuning is never load-bearing
            log_failure(_LOG, "post-import tuning pass failed", exc, *self._secrets(), level=logging.WARNING)
        finally:
            with self._lock:
                self._live = None
                # Reached only if the stage actually ran (the Stop check returns above
                # it), so a stopped run leaves this False and never reads as complete.
                self._tuning_done = True

    # -- the checkpoint group ------------------------------------------------ #
    def _decide_hold(self, idx: int, item: dict) -> bool:
        """Should THIS item stop short of the swap and leave its merge in the
        carried working copy?

        Four conditions, all of them necessary:

        * K > 1 -- at the shipped default this returns False for every item and
          nothing below ever runs.
        * the item is a CORPUS backup. The other kinds (legacy archives, large-data
          folders, newsletters) do not go through ``run_restore``'s working copy at
          all, and the newsletter import in particular reads the live corpus to
          screen against it, so a group must be committed before one runs.
        * the group would not be FULL -- K counts the backups that share one
          checkpoint, so the K-th item of a group is the one that commits it.
        * something after this item will actually MERGE. Not merely "another corpus
          item exists": an artifact this corpus has already merged is answered from
          one small JSON read and never opens a working copy, so if every remaining
          corpus item is a repeat, this item is the last one that can commit the
          group and holding it would strand the whole group.
        """
        # MEASURED, not assumed: at K = 1 the group-full check below ALSO returns
        # False for every item (`open_items + 1 >= 1` holds for any non-negative
        # count), so a mutation that deletes this line alone changes nothing. It
        # stays as a belt on the shipped default rather than as the mechanism: an
        # off-by-one in that comparison (`>` for `>=`) would otherwise let K = 1 hold
        # an item, which is the one behaviour the default exists to make unreachable.
        # The mutation matrix reverts BOTH together, because reverting one proves
        # nothing about a property two clauses hold (the recorded 2026-08-02 lesson).
        if self._checkpoint_k <= 1 or item.get("kind") != "corpus":
            return False
        with self._lock:
            open_items = len(self._group.item_ids) if self._group is not None else 0
        if open_items + 1 >= self._checkpoint_k:
            return False
        return self._another_item_will_merge(idx)

    def _is_final_activation(self, idx: int, item: dict, hold: bool) -> bool:
        """Is this item's swap the run's LAST activation (R827/R830, row 408 R7a)?

        An activation that another corpus merge will follow is an intermediate
        checkpoint: its file check may be scoped to the tables the merge wrote,
        because the run's final activation checks the whole file. A question this
        cannot answer is treated as final, so that doubt buys the full check. One
        doubt goes the other way: a later item whose digest cannot be read counts
        as "will merge" (:meth:`_another_item_will_merge`, which must agree with the
        skip rule), so this one may be scoped and the later item may then never
        activate. The record this activation leaves owes the whole-file check, and
        the run's end (or the next start) runs it before the run can read as done.
        """
        if hold or item.get("kind") != "corpus":
            return True
        try:
            return not self._another_item_will_merge(idx)
        except Exception as exc:  # noqa: BLE001
            log_failure(
                _LOG,
                f"could not tell whether {item.get('id')} is the run's last activation; checking the whole file",
                exc,
                *self._secrets(),
                level=logging.WARNING,
            )
            return True

    def _another_item_will_merge(self, idx: int) -> bool:
        """True when some corpus item AFTER ``idx`` would open a working copy.

        Uses the SAME two questions the item itself will ask (the artifact's digest,
        and whether this corpus already carries it), rather than a second rule that
        could disagree with the one that decides. A digest that cannot be read is
        treated as "will merge", because an unknown digest never matches the
        already-merged skip either -- the two answers stay consistent.
        """
        from src.backup.merge import artifact_source_digest, find_completed_import

        with self._lock:
            in_group = set(self._group.digests) if self._group is not None else set()
        # A later copy of THIS item is skipped too, once this one has merged: counted as "will merge", it left the last real backup held
        # with nothing after it to commit the group, and the whole group was thrown away at the end (the same backup listed twice).
        try:
            own = artifact_source_digest(self._items[idx].get("path") or "")
        except Exception:  # noqa: BLE001 - unreadable matches nothing, as below
            own = None
        if own:
            in_group.add(own)
        for later in self._items[idx + 1 :]:
            if later.get("kind") != "corpus":
                # A non-corpus item ENDS the group, so nothing beyond it can commit
                # this one -- see _decide_hold.
                return False
            if later.get("force"):
                return True
            try:
                digest = artifact_source_digest(later.get("path") or "")
            except Exception:  # noqa: BLE001 - unreadable reads as "will merge"
                return True
            if not digest:
                return True
            if digest in in_group:
                continue
            try:
                if find_completed_import(digest) is None:
                    return True
            except Exception:  # noqa: BLE001 - same direction: assume it will merge
                return True
        return False

    def _open_group(self) -> _CheckpointGroup:
        """Create the run's carried working-copy directory and register it as a LIVE
        staging path, so the stale-staging janitor's age guard can never reclaim it
        mid-run (the same protection the pre-restore snapshot takes)."""
        from contextlib import ExitStack

        from src.backup.stream_backup import active_staging

        group = _CheckpointGroup(dir=_new_group_dir())
        guard = ExitStack()
        guard.enter_context(active_staging(group.dir))
        with self._lock:
            self._group = group
            self._group_guard = guard
        return group

    def _release_group(self) -> _CheckpointGroup | None:
        with self._lock:
            group, guard = self._group, self._group_guard
            self._group, self._group_guard = None, None
        if guard is not None:
            try:
                guard.close()
            except Exception as exc:  # noqa: BLE001 - a registry release must never fail a run
                log_failure(_LOG, "releasing the checkpoint group's staging guard failed", exc, *self._secrets(), level=logging.WARNING)
        return group

    #: How much of a failure's own text a discarded or errored item keeps (the discard reason and
    #: ``item["error"]``). It protects the one sentence a refusal gives (the memory refusal runs to about
    #: 250 characters) while the text is saved to the queue file for EVERY item of the group; the cut is
    #: made AFTER the scrub, never before it.
    _FAILURE_TEXT_KEEP = 600

    def _secrets(self) -> tuple[str, ...]:
        """Every key this run holds (the run's two defaults and each item's own), for the scrub of every record it writes."""
        held = [self._passphrase, self._corpus_passphrase]
        for pair in self._item_keys.values():
            held.extend(pair)
        return tuple(k for k in held if k)

    def _keys_for(self, item: dict) -> tuple[str, str]:
        """``(backup passphrase, corpus passphrase)`` for ``item``: its own where it gave one, else the run's."""
        own_backup, own_corpus = self._item_keys.get(str(item.get("id")), ("", ""))
        return (own_backup or self._passphrase, own_corpus or self._corpus_passphrase)

    def _drop_keys(self) -> None:
        """Forget every key the run held."""
        self._passphrase = ""
        self._corpus_passphrase = ""
        self._item_keys = {}

    def _scrubbed(self, value: Any) -> Any:
        """``value`` (a string, or a report) with the backup's passphrase and the corpus passphrase taken
        out in every form, checked once more, and withheld whole on any failure
        (``secret_scrub.scrubbed_value``)."""
        return scrubbed_value(value, *self._secrets())

    def _failure_text(self, failure: BaseException | str) -> str:
        """The failure's text for the queue file and the status: scrubbed first, THEN cut."""
        if isinstance(failure, BaseException):
            return record_text(failure, *self._secrets(), typed=False, limit=self._FAILURE_TEXT_KEEP)
        return scrubbed(failure, *self._secrets())[: self._FAILURE_TEXT_KEEP]

    def _discard_group(self, reason: str, *, why: str = "group-discarded") -> None:
        """Throw the carried working copy away and SAY which items went with it.

        Row 824/825: said in three places, never only one. The item's state ("discarded", with the reason and a one-word
        ``discarded_cause``), and the item's own run journal, which ended "ok" (merged into the working copy) or
        "skipped-already-merged" (its twin is in that copy) before the group's fate was known (``runlog.mark_discarded``).
        An item skipped because its twin is in THIS group goes too: its twin's merge is thrown away here, so nothing of it
        reached the corpus, and left "done" it would never be imported again."""
        group = self._release_group()
        if group is None:
            return
        shutil.rmtree(group.dir, ignore_errors=True)
        if not group.item_ids and not group.twin_ids:
            return
        # The reason can carry a failed item's scrubbed text, which a log does not repeat (CodeQL's
        # clear-text-logging query cannot tell a scrubbed string from a secret); it is on each
        # discarded item below.
        _LOG.warning(
            "discarding %d staged import(s) and %d skipped twin(s) with the checkpoint group",
            len(group.item_ids), len(group.twin_ids),
        )
        marked: list[dict] = []
        with self._lock:
            for it in self._items:
                staged = it.get("id") in group.item_ids and it.get("state") == "staged"
                twin = it.get("id") in group.twin_ids and it.get("state") == "done"
                if staged or twin:
                    it["state"] = "discarded"
                    it["discarded_reason"] = reason
                    it["discarded_cause"] = why
                    marked.append(dict(it))
            self._thrown_away = [str(it.get("id")) for it in marked]
            self._save()
        # AFTER the states are saved, never before: the journal is a record of what the queue decided.
        _mark_journals_discarded(marked)

    def _group_landed(self) -> bool:
        """Is the open group's working copy the live library already (an item that failed after its switch)? Said only when the copy has
        left its place AND the live library names every backup of the group as merged; a doubt, a wipe or a library file that is
        gone (asking would make a new one) reads as no. Never raises."""
        with self._lock:
            group = self._group
            digests = sorted(group.digests) if group is not None else []
        if group is None or not group.item_ids or not digests or self._stopped_all_since_run():
            return False
        try:
            from src.backup.merge import find_completed_import
            from src.backup.sqlite_backup import live_db_path

            if os.path.lexists(group.working) or not os.path.lexists(live_db_path()):
                return False
            return all(find_completed_import(d) is not None for d in digests)
        except Exception as exc:  # noqa: BLE001
            log_failure(_LOG, "could not tell whether the group's copy is the library now", exc, *self._secrets(), level=logging.WARNING)
            return False

    def _commit_group(self, committed_by: dict | None = None) -> None:
        """The checkpoint landed: the swap MOVED the working copy onto the live
        corpus, so every item that had been staged into it is now imported."""
        group = self._release_group()
        if group is None:
            return
        landed: list[dict] = []
        if group.item_ids:
            with self._lock:
                for it in self._items:
                    if it.get("id") in group.item_ids and it.get("state") == "staged":
                        it["state"] = "done"
                        landed.append(it)
                    elif it.get("id") in group.twin_ids and isinstance(it.get("summary"), dict):
                        it["summary"]["in_open_checkpoint_group"] = False  # its twin is saved now
                self._save()
        # The corpus of every held item is live AND recorded as done now, so their living
        # sources merge now: after the save, so a kill during a long lane merge never leaves
        # a live corpus labelled "staged" (and later "discarded"); before the group's
        # directory, which holds their members, goes. A kill here leaves the lanes owed.
        self._merge_held_lanes(group)
        shutil.rmtree(group.dir, ignore_errors=True)
        if not landed:
            return
        # AFTER the states above are recorded, never before: the report is a record of
        # what happened, and a report that cannot be written must not be able to change
        # what the run says it imported.
        for it in landed:
            self._persist_held_report(it, committed_by)

    def _merge_held_lanes(self, group: _CheckpointGroup) -> None:
        """Merge the held items' lane members (R729). Never raises; each item's report
        says what its lanes did, and a lane that does not merge stays owed for a re-import."""
        if not group.held_lanes:
            return
        try:
            from src.backup.lane_merge import (
                mark_lanes_owed,
                merge_staged_lanes,
                record_lane_outcome,
            )
            from src.database.connect import get_passphrase
        except Exception as exc:  # noqa: BLE001 - the commit stands whatever the lanes do
            _LOG.warning("could not merge the held living sources (%s)", type(exc).__name__)
            return
        by_id = {str(it.get("id")): it for it in self._items}
        for item_id, held in group.held_lanes:
            item = by_id.get(item_id)
            if item is None:
                continue
            try:
                backup_key, corpus_key = self._keys_for(item)
                # Counts an attempt, as the non-held path does, so a held lane that keeps
                # failing at commit runs out of attempts like any other.
                mark_lanes_owed(held.get("digest"), held.get("members") or [])
                living = merge_staged_lanes(
                    Path(str(held.get("dir"))), held.get("members") or [], [corpus_key, get_passphrase(), backup_key]
                )
                record_lane_outcome(held.get("digest"), living)
                summary = item.get("summary")
                rep = summary.get("report") if isinstance(summary, dict) else None
                if isinstance(rep, dict):
                    rep["living_sources"] = living  # what _persist_held_report writes
            except Exception as exc:  # noqa: BLE001 - one item's lanes never cost the commit
                # log_failure also takes out every secret the process holds (the live key included).
                log_failure(_LOG, "merging a held backup's living sources failed", exc, *self._secrets(), level=logging.WARNING)

    # -- the persisted record (2026-09-26, I7) -------------------------------- #
    def _run_stamp(self, item: dict) -> dict:
        """Which run, and which backup of it, a persisted report belongs to."""
        position = next((i + 1 for i, it in enumerate(self._items) if it is item), None)
        return {
            "id": self._run_id,
            "item_id": item.get("id"),
            "label": item.get("label"),
            "path": item.get("path"),
            "kind": item.get("kind"),
            "position": position,
            "items_total": len(self._items),
        }

    def _persist_left_out_report(self, items_total: int) -> None:
        """Row 1246: the backups this run left out (row 1231, R1114), as an import report of their own kind, so Settings >
        Import history, the "Last import" line and the backup export keep naming them after the run, a restart or a clear.

        Written once, as the run starts (they never run, so no later step has news of them), stamped with the run like
        every report of it. Only the four sanitised fields of each entry go in (label, why, a fixed reason, what went with
        it); the run's keys are scrubbed from it as from every report. Best-effort: a record never costs the import."""
        left_out = list(self._left_out)
        if not left_out:
            return
        try:
            from src.backup.import_reports import persist_import_report

            persist_import_report(
                LEFT_OUT_REPORT_KIND,
                {
                    "kind": LEFT_OUT_REPORT_KIND,
                    "outcome": LEFT_OUT_REPORT_KIND,
                    "left_out": left_out,
                    "left_out_total": len(left_out),
                    "import_run": {"id": self._run_id, "items_total": items_total + len(left_out)},
                },
                run_id=str(self._run_id or ""),
                secrets=self._secrets(),
            )
        except Exception as exc:  # noqa: BLE001 - a record must never cost the import it records
            _LOG.warning("could not persist the left-out report of run %s (%s)", self._run_id, type(exc).__name__)

    def _persist_held_report(self, item: dict, committed_by: dict | None) -> None:
        """A HELD backup's own import report, written once its checkpoint has landed.

        ``run_restore`` persists a report only on its commit path, so a held item --
        whose merge landed in the carried working copy and reached the corpus through a
        LATER item's swap -- left none, and the history of a four-backup import at K = 3
        read as the two backups that happened to swap. Written from the report the
        item's own merge produced: its plan counts exactly what THIS backup added,
        measured against the working copy the earlier items had already merged into, so
        the reports of one run never count an article twice. Best-effort."""
        try:
            summary = item.get("summary") or {}
            rep = summary.get("report") if isinstance(summary, dict) else None
            if not isinstance(rep, dict) or not rep.get("held"):
                return
            from src.backup.import_reports import persist_import_report

            by = (committed_by or {}).get("label") or (committed_by or {}).get("id")
            out = dict(rep)
            out.pop("working_copy", None)  # consumed by the swap; the path no longer exists
            out["committed"] = True
            out["committed_at_checkpoint"] = {"by_item": by}
            out["held_note"] = (
                "merged into the import's working copy and verified, then written to your "
                f"corpus by the checkpoint that saved {by or 'the next backup'}"
            )
            out["import_run"] = self._run_stamp(item)
            persist_import_report(
                "restore",
                out,
                run_id=str(rep.get("batch_id") or item.get("id") or ""),
                secrets=self._secrets(),
            )
        except Exception as exc:  # noqa: BLE001 - a record must never cost the import it records
            _LOG.warning(
                "could not persist the import report of held item %s (%s)", item.get("id"),
                type(exc).__name__,
            )

    def _stamp_persisted_report(self, item: dict, report: dict) -> None:
        """Name the backup a report the restore already persisted came from: its folder,
        its path and its run. Every report of a run said only ``(oo-backup-3)``."""
        try:
            path = report.get("persisted_report_path") if isinstance(report, dict) else None
            if not path:
                return
            from src.backup.import_reports import annotate_import_report

            annotate_import_report(
                Path(str(path)), {"import_run": self._run_stamp(item)}, secrets=self._secrets()
            )
        except Exception as exc:  # noqa: BLE001 - a record must never cost the import it records
            _LOG.warning(
                "could not name the source on the report of %s (%s)", item.get("id"), type(exc).__name__
            )

    def _after_item(self, item: dict, summary: dict) -> None:
        """Fold one finished item into the group's bookkeeping."""
        if summary.get("skipped") == "already-merged" and summary.get("in_open_checkpoint_group"):
            # Row 825: skipped because its twin is in the OPEN group. It rides on that group's fate: a commit lands the
            # twin (and so this backup), a discard loses both (``_discard_group``).
            group = self._group
            if group is not None:
                with self._lock:
                    group.twin_ids.append(str(item.get("id")))
            return
        if summary.get("held"):
            group = self._group
            if group is not None:
                with self._lock:
                    group.item_ids.append(str(item.get("id")))
                    if summary.get("source_digest"):
                        group.digests.add(str(summary["source_digest"]))
                    if isinstance(summary.get("held_lanes"), dict):
                        group.held_lanes.append((str(item.get("id")), summary["held_lanes"]))
            return
        if item.get("kind") == "legacy":
            # The legacy path returns run_restore's report itself.
            self._stamp_persisted_report(item, summary)
        if item.get("kind") != "corpus":
            return
        report = summary.get("report") or {}
        if report.get("committed"):
            # R843: a whole-file-checked activation is evidence for the file it put in place, read right after its swap.
            # A scoped one is not; the owed check that follows it is (``_check_owed_corpus``).
            ver = report.get("verification")
            if isinstance(ver, dict) and ver.get("file_check") == "full" and ver.get("file_ok") is True:
                self._note_checked_whole()
            self._commit_group(committed_by=item)
            # After the held reports, so the committing backup's report stays the newest
            # file of its group -- the history lists them in the order they landed.
            self._stamp_persisted_report(item, report)
        elif report.get("refused"):
            # The merge landed and the verification refused it, so the copy carries
            # rows nothing has vouched for. Same answer as a raised failure.
            shared = self._group is not None and bool(self._group.item_ids)
            self._discard_group(
                sentence.said(
                    "post-merge verification refused {named}, so the shared working copy could not be trusted",
                    named=item.get("label") or item.get("id"),
                ),
                why="verification-refused",
            )
            if shared:  # row 1822: whose fault it was is not known; by itself it is
                with self._lock:
                    self._thrown_away.append(str(item.get("id")))

    def _stopped_all_since_run(self) -> bool:
        """Row 1110: did a shutdown or a wipe (``stop_all_jobs``) begin since this run started? Unreadable reads as yes."""
        try:
            from src.jobs.background import stop_all_count

            return stop_all_count() != self._stop_all_at_run
        except Exception:  # noqa: BLE001
            return True

    def _wait_ender(self) -> Callable[[], bool]:
        """When a wait of this run ends without the work it waited for (row 1110): the run's Stop, or a shutdown or a wipe since the
        run began (``stop_all_jobs``, which the panic wipe and the erase call)."""
        from src.jobs.background import stop_all_count

        seq = stop_all_count()
        self._stop_all_at_run = seq
        stop = self._stop
        def ender() -> bool:  # the run's own object: ``writer_wait.give_back`` and the wait setting's exit compare it
            return stop.is_set() or stop_all_count() != seq

        self._run_ender = ender
        return ender

    def _wait_for_writers(self, item: dict) -> None:
        """Row 1110: before an item that restores into the corpus, wait while a job the operator started writes to it (or an export
        reads it, or a rebuild switches it), the dialog saying what it waits for; go on by itself when it ends. Raises the stop's
        refusal when the run's Stop, a shutdown or a wipe ends the wait. Nothing is paused or cancelled here: the jobs the app
        started by itself are paused for the whole run by ``jobs_paused_for_import`` (and asked again by each restore's check)."""
        if item.get("kind") not in ("corpus", "legacy"):
            return
        group = self._group
        if group is not None and group.working.exists():
            # A checkpoint group holds merges in a copy taken before what this would wait for wrote: waiting would let the swap throw
            # those writes away. The restore's own check refuses instead, as R659 did, and the group is discarded.
            return
        from src.backup.merge import (
            WaitStopped,
            _blocking_labels,
            refuse_for_parked_writers,
            writer_jobs_refusal,
        )

        stop = self._stop
        ender = writer_wait.wait_policy() or (lambda: stop.is_set() or self._stopped_all_since_run())
        while writer_jobs_refusal() is not None:
            refuse_for_parked_writers()  # a job parked for this run's own window is never waited for (it waits for the run)
            # A backup staged ahead (row 422) is not kept on disk while the run waits: its item stages again when it comes.
            self._drop_prestage("the import waits for other work; the backup staged ahead is not kept meanwhile")
            if not writer_wait.wait_a_moment(ender, _blocking_labels()):
                raise WaitStopped(writer_wait.STOPPED_WHILE_WAITING)
        writer_wait.clear()

    def _run_item(self, item: dict, *, hold: bool = False) -> dict:
        kind = item["kind"]
        if kind == "corpus":
            return self._run_corpus(item, hold=hold)
        if kind == "legacy":
            return self._run_legacy(item)
        if kind == "blobs":
            return self._run_blobs(item)
        if kind == "newsletters":
            return self._run_newsletters(item)
        raise ValueError(sentence.said("unknown import kind {kind!r}", kind=kind))

    def _note_stage(self, live: dict) -> None:
        """Record how far the RUNNING item has got through the four stages.

        A HIGH-WATER MARK, not the live phase: run_restore's stages are ordered but
        a reader polling once a second sees whichever one happened to be in flight,
        and a row that went back a stage because a cheap post-swap step reported
        late would be describing the poll rather than the import. ``max`` is the
        whole mechanism.

        Call under ``self._lock``. Never raises: a stage number is a rendering
        convenience, and a bookkeeping fault must not be able to fail an import (the
        same rule the group's own bookkeeping is held to, one function over).
        """
        try:
            idx = self._cursor
            if not (0 <= idx < len(self._items)):
                return
            item = self._items[idx]
            if item.get("kind") not in STAGE_WALKING_KINDS:
                return
            p = live.get("progress") if isinstance(live.get("progress"), dict) else live
            if item.get("kind") == "corpus":
                import_progress.note(item, p or {})
            s = stage_for_phase((p or {}).get("phase"))
            if s is None:
                return
            prev = item.get("stage_reached")
            item["stage_reached"] = s if not isinstance(prev, int) else max(prev, s)
        except Exception as exc:  # noqa: BLE001 - bookkeeping must never cost an import
            log_failure(_LOG, "could not record the import stage", exc, *self._secrets(), level=logging.DEBUG)

    def _note_past(self, live: dict) -> None:
        """Once per backup, when its merge has begun: the finished import to compare its time with (row 1663).

        Outside ``self._lock``: it reads journals from the disk, and the status must not wait for that. Never raises."""
        try:
            p = live.get("progress") if isinstance(live.get("progress"), dict) else live
            run = runlog.active()
            size = getattr(run, "staged_bytes", None)
            if size is None or run is None or (p or {}).get("phase") != "merging":
                return
            if self._past_import is None or self._past_import[0] != run.run_id:
                past = import_progress.nearest_past_import(size, held=import_progress.is_held(p or {}))
                with self._lock:
                    self._past_import = (run.run_id, size, past)
        except Exception as exc:  # noqa: BLE001 - a comparison must not be able to fail an import
            log_failure(_LOG, "could not read the earlier imports", exc, *self._secrets(), level=logging.DEBUG)

    def _await(self, status_fn, cancel_fn, *, poll: float = 0.4, on_poll=None) -> dict:
        """Drive one sub-manager to a terminal state, mirroring its live progress.

        The queue's own Stop reaches the sub-job through ``cancel_fn`` (once), then
        keeps waiting for it to actually finish: abandoning the wait would leave a
        thread still writing while the next item started."""
        cancelled = False
        while True:
            st = status_fn() or {}
            state = str(st.get("state") or "")
            with self._lock:
                self._live = st
                self._note_stage(st)
            self._note_past(st)
            if on_poll is not None:
                try:
                    on_poll(st)
                except Exception as exc:  # noqa: BLE001 - a throughput hook never costs the item in flight
                    log_failure(_LOG, "the import's poll hook failed", exc, *self._secrets(), level=logging.WARNING)
            if state in ("done", "error", "cancelled", "stopped", "paused", "idle"):
                if state == "error":
                    raise RuntimeError(str(st.get("error") or "the job failed"))
                return st
            if self._stop.is_set() and not cancelled:
                cancelled = True
                try:
                    cancel_fn()
                except Exception as exc:  # noqa: BLE001
                    log_failure(_LOG, "cancelling a sub-job failed", exc, *self._secrets(), level=logging.WARNING)
            time.sleep(poll)

    def _run_corpus(self, item: dict, *, hold: bool = False) -> dict:
        from src.backup.volume_job import get_volume_manager

        mgr = get_volume_manager()
        # THE GROUP is opened lazily, by the first item that is going to use it --
        # so a K > 1 run that happens to contain a single corpus backup never
        # creates a directory it does not need, and a K = 1 run never reaches here
        # at all (``_decide_hold`` returns False before any of this).
        group = self._group
        if group is None and hold:
            group = self._open_group()
        working_copy = group.working if group is not None else None
        already = frozenset(group.digests) if group is not None else frozenset()
        # REFUSED, never silently ignored. ``include_newsletters=False`` drops a
        # category from the STAGED plaintext copy before the merge reads it, and a
        # volume-set restore stages inside VolumeBackupManager._run_restore, which has
        # no such seam. Accepting the flag and discarding it would tell an operator
        # their selective restore took effect when it did not -- the same family as an
        # opt-out answered with a 200 and dropped (2026-09-16). A loud refusal names
        # the one path that can honour it.
        if not bool(item.get("include_newsletters", True)):
            raise ValueError(
                "include_newsletters=false is not available for a volume corpus "
                "backup: the selective filter runs on a staged single-file artifact, "
                "which this path does not produce. Import it without the filter, or "
                "use a legacy single-file archive, where it is honoured."
            )
        backup_key, corpus_key = self._keys_for(item)
        prestaged, prestage_note = self._take_prestage(item)
        handed = False
        try:
            mgr.start_restore(
                item["path"], backup_key, force=bool(item.get("force")),
                corpus_passphrase=corpus_key or None,
                working_copy=working_copy, hold_after_merge=hold,
                final_activation=self._final_activation,
                already_merged_digests=already,
                allow_unverified=bool(item.get("allow_unverified")),
                trust_fetch_history=item.get("trust_fetch_history"),
                place_hf_models=item.get("place_hf_models") is True,
                sample_checked_carry=item.get("sample_checked_carry") is True,
                **({"prestaged": prestaged} if prestaged is not None else {}),
            )
            handed = True
        finally:
            if prestaged is not None and not handed:  # the job never started, so the staging is still the queue's
                from src.backup.artifact import cleanup_staging
                from src.backup.stream_backup import unregister_active_staging

                cleanup_staging(prestaged)
                unregister_active_staging(prestaged.staging_dir)
        try:
            st = self._await(mgr.status, mgr.cancel, on_poll=lambda live: self._maybe_prestage_next(item, live))
        finally:
            if prestaged is not None:
                from src.backup.stream_backup import unregister_active_staging

                # The restore removed it with its own staging; until it ended, the sweep left it alone.
                unregister_active_staging(prestaged.staging_dir)
        summary = st.get("summary") or {}
        rep = summary.get("report") or {}
        out = {
            "report": rep,
            "state": st.get("state"),
            "held": bool(summary.get("held")),
            "source_digest": summary.get("source_digest"),
        }
        if prestage_note:
            out["prestage"] = prestage_note
        if rep.get("incomplete") is True:
            out["incomplete"] = True  # R873: a corpus segment of the backup was not restored (the report names it)
        if isinstance(summary.get("held_lanes"), dict):
            out["held_lanes"] = summary["held_lanes"]
        if summary.get("journal_run_id"):
            out["journal_run_id"] = summary["journal_run_id"]  # row 824: so a later discard reaches this item's journal
        # An artifact already merged completes in milliseconds with no report. Say so
        # explicitly: a fast, empty success is otherwise indistinguishable from a
        # failure that produced nothing, and the queue's own log is where the
        # operator looks to find out which of the two happened.
        if summary.get("skipped") == "already-merged":
            out["skipped"] = "already-merged"
            out["merged_as_batch"] = summary.get("merged_as_batch")
            out["merged_at"] = summary.get("merged_at")
            # Which of the two answers it was: already in the corpus (a batch and a
            # date), or already in THIS run's unsaved working copy (neither). The
            # restore sets it; dropping it here left the row unable to say which.
            out["in_open_checkpoint_group"] = bool(summary.get("in_open_checkpoint_group"))
        return out

    # -- row 422 P1: the next item's staging under this item's merge ---------- #

    def _next_corpus_item(self, item: dict) -> dict | None:
        """The item right after ``item`` when it is a corpus backup still waiting its turn, else None."""
        with self._lock:
            try:
                idx = next(i for i, it in enumerate(self._items) if it is item)
            except StopIteration:
                return None
            nxt = self._items[idx + 1] if idx + 1 < len(self._items) else None
            if nxt is None or nxt.get("kind") != "corpus" or nxt.get("state") != "queued":
                return None
            if not bool(nxt.get("include_newsletters", True)):
                return None  # refused at its own turn (``_run_corpus``): nothing to stage for it
            return nxt

    def _maybe_prestage_next(self, item: dict, live: dict) -> None:
        """Start staging the next corpus backup once this one's merge has begun (row 422 P1). Once per item."""
        if self._prestage is not None or self._stop.is_set() or not prestage_enabled():
            return
        if str(live.get("state") or "") != "running":
            return
        prog = live.get("progress") if isinstance(live.get("progress"), dict) else live
        # Inside the merge proper (its step pings carry ``merge_step``): this item's staging is done and its working
        # copy is made, so the two stagings never compete for the disk and the space the merge still needs is known.
        if str((prog or {}).get("phase") or "") != "merging" or (prog or {}).get("merge_step") is None:
            return
        nxt = self._next_corpus_item(item)
        if nxt is None:
            return
        pre = _Prestage(item_id=str(nxt.get("id")))
        this_digest = None
        try:
            from src.backup.merge import artifact_source_digest

            this_digest = artifact_source_digest(Path(item["path"]))
        except Exception:  # noqa: BLE001 - unknown never matches; the next item's own skip still runs
            this_digest = None
        reserve = self._merge_in_flight_reserve(Path(item["path"]))
        pre.thread = threading.Thread(
            target=self._prestage_worker, args=(pre, nxt, this_digest, reserve), daemon=True, name="import-prestage"
        )
        try:
            pre.thread.start()
        except RuntimeError as exc:  # no thread to be had (R393): the item stages at its own turn
            log_failure(_LOG, "staging the next backup ahead could not start; it stages at its own turn", exc,
                        level=logging.INFO)
            return
        # Recorded only once the thread runs, so every later join is of a started thread.
        with self._lock:
            self._prestage = pre

    def _prestage_worker(self, pre: _Prestage, nxt: dict, this_digest: str | None, reserve: int) -> None:
        """Stage ``nxt`` with the restore's own reader, counting the merge in flight in the free-space preflight.

        Nothing here can fail the import: a decline or a failure leaves the item to stage at its own turn, where the
        same reader runs again and reports in full. Only a decline for space is said (its words name the numbers).
        Once the queue has let go of it (``cancel``), the worker removes what it made and says nothing more."""
        from src.backup.artifact import BackupSpaceError, cleanup_staging, read_volume_backup
        from src.backup.merge import (
            artifact_source_digest,
            check_memory_before_staging,
            find_completed_import,
        )
        from src.backup.stream_backup import (
            STREAM_KIND,
            NeedsRepair,
            backup_key_opens,
            register_active_staging,
        )
        from src.backup.volumes import VolumeStopped, load_manifest

        t0 = time.monotonic()
        try:
            src = Path(nxt["path"])
            if load_manifest(src).get("kind") != STREAM_KIND:
                pre.note = {"used": False, "reason": "not-a-streamed-set"}
                return
            digest = artifact_source_digest(src)
            group = self._group
            if not nxt.get("force") and digest and (
                digest == this_digest
                or (group is not None and digest in group.digests)
                or find_completed_import(digest) is not None
            ):
                pre.note = {"used": False, "reason": "already-merged"}  # its own turn says so, in full
                return
            backup_key, corpus_key = self._keys_for(nxt)
            # Passphrases are never stored: the next backup is staged early only with a key this run already holds in
            # memory for it, and only once that key opens its first volume. A backup with no key here is not touched
            # until its own turn (one chunk is read, and nothing is written).
            if not backup_key_opens(src, backup_key):
                pre.note = {"used": False, "reason": "no-passphrase"}
                return
            try:
                check_memory_before_staging()  # the merge in flight took its headroom when it started: ask again now
            except Exception:  # noqa: BLE001 - short (or unknown) memory: no staging beside the merge
                pre.note = {"used": False, "reason": "memory"}
                return
            staged = read_volume_backup(
                src,
                backup_key,
                corpus_passphrase=corpus_key or None,
                should_stop=lambda: pre.cancel.is_set() or self._stop.is_set(),
                reserve_bytes=reserve,
                reserve_what=PRESTAGE_WHAT,
                repair=False,  # a damaged set is repaired at its own turn, never by writing into its folder under a merge
            )
            with pre.lock:
                if pre.cancel.is_set():
                    cleanup_staging(staged)
                    return
                # Kept out of the stale-staging sweep while it waits for its turn (it can wait a whole merge, past the
                # sweep's age rule); handed over, it stays registered until that item's restore has ended.
                register_active_staging(staged.staging_dir)
                pre.staged = staged
                pre.digest = digest
            pre.note = {"used": True, "staged_ahead_s": round(time.monotonic() - t0, 3)}
        except VolumeStopped:
            return  # the queue let go of it; the reader removed its own folder
        except NeedsRepair:
            pre.note = {"used": False, "reason": "needs-repair"}
        except BackupSpaceError as exc:
            if pre.cancel.is_set():
                return
            pre.note = {"used": False, "reason": "space", "detail": record_text(exc, *self._secrets(), typed=False)}
            _LOG.info("import: the next backup is staged at its own turn: %s", pre.note["detail"])
        except Exception as exc:  # noqa: BLE001 - its own turn stages it again and reports what goes wrong
            if pre.cancel.is_set():
                return  # the run is over: its secrets may no longer be held for scrubbing, so nothing is logged
            pre.note = {"used": False, "reason": "failed"}
            log_failure(_LOG, "staging the next backup ahead failed; it stages at its own turn", exc,
                        *self._secrets(), level=logging.INFO)

    #: The share of the incoming corpus added to the reserve for what the merge in flight writes beside its working
    #: copy: the scratch file of an encrypted merge (measured at most 118 bytes per grouped row, row 409's bench) and
    #: the journal and page splits of the working copy.
    _RESERVE_CORPUS_MARGIN = 0.25

    @classmethod
    def _merge_in_flight_reserve(cls, src: Path) -> int:
        """Space the merge in flight may still write on the data drive once its working copy exists. It is counted
        generously, so staging ahead declines rather than competes:

        - the safety copy it takes before the swap: up to the live corpus's size;
        - everything its backup brings in: each member's plaintext size from the manifest (the working copy's growth,
          the large files it copies into place after the commit, the living-source stores it merges);
        - a quarter of its corpus again, for the scratch file and the working copy's journal.

        An unknown size stages nothing. The reserve only adds to what the preflight asks for, so it can make a staging
        ahead less likely, never more."""
        try:
            from src.backup.sqlite_backup import live_db_path
            from src.backup.volumes import load_manifest

            p = live_db_path()
            live = p.stat().st_size if p.exists() else 0
            members = load_manifest(src).get("members") or []
            corpus = [m for m in members if m.get("role") == "corpus"]
            if not corpus:
                return 1 << 62
            everything = sum(int(m.get("plaintext_bytes") or 0) for m in members)
            margin = int(sum(int(m.get("plaintext_bytes") or 0) for m in corpus) * cls._RESERVE_CORPUS_MARGIN)
            return live + everything + margin
        except Exception:  # noqa: BLE001 - unknown size: the reserve cannot be counted, so nothing is staged ahead
            return 1 << 62

    def _take_prestage(self, item: dict) -> tuple[Any, dict[str, Any] | None]:
        """Hand ``item`` its staging if one was taken for it (waiting for it to finish, as its own staging would have
        taken that long anyway), with the note its summary carries. Any other staging in flight is removed, and so is
        one whose backup folder no longer holds what was staged."""
        with self._lock:
            pre, self._prestage = self._prestage, None
        if pre is None:
            return None, None
        if pre.item_id != str(item.get("id")):
            self._let_go(pre)
            return None, None
        if pre.thread is not None and pre.thread.ident is not None:
            pre.thread.join()
        note = dict(pre.note) or {"used": False, "reason": "not-taken"}
        if pre.staged is None:
            note["used"] = False
            return None, note
        try:
            from src.backup.merge import artifact_source_digest

            now = artifact_source_digest(Path(item["path"]))
        except Exception:  # noqa: BLE001 - unknown is not the same folder
            now = None
        if now is None or now != pre.digest:
            self._let_go(pre)
            return None, {"used": False, "reason": "changed-since-staged"}
        return pre.staged, note

    def _drop_prestage(self, reason: str) -> None:
        """Let go of a staging taken ahead that no item took. Never waits for the worker: a Stop stays immediate, and a
        worker still reading stops at its next volume and removes its own folder."""
        with self._lock:
            pre, self._prestage = self._prestage, None
        if pre is not None:
            _LOG.info("import: a staging taken ahead was removed: %s", reason)
            self._let_go(pre)

    @staticmethod
    def _let_go(pre: _Prestage) -> None:
        """Remove ``pre``'s staging now if it is published; otherwise mark it so its worker removes it."""
        from src.backup.artifact import cleanup_staging
        from src.backup.stream_backup import unregister_active_staging

        with pre.lock:
            pre.cancel.set()
            staged, pre.staged = pre.staged, None
        if staged is not None:
            cleanup_staging(staged)
            unregister_active_staging(staged.staging_dir)

    def _run_legacy(self, item: dict) -> dict:
        # The endpoint's own extracted helper -- ONE legacy-restore code path, so the
        # queue can never drift from the single-archive route.
        from src.api.backup_v2 import restore_legacy_path

        return restore_legacy_path(
            item["path"], self._keys_for(item)[0], should_stop=self._stop.is_set,
            # The two options that used to live only on /v2/restore/* (Q214 = a).
            # ``restore_legacy_path`` has always accepted both, so this is wiring: a
            # caller that sends neither gets today's behaviour unchanged.
            allow_unverified=bool(item.get("allow_unverified")),
            include_newsletters=bool(item.get("include_newsletters", True)),
            trust_fetch_history=item.get("trust_fetch_history"),
            sample_checked_carry=item.get("sample_checked_carry") is True,
        )

    def _run_blobs(self, item: dict) -> dict:
        from src.backup.folder_backup import get_folder_manager

        mgr = get_folder_manager()
        mgr.start(item["path"], item.get("categories") or [], mode="restore")
        st = self._await(mgr.status, mgr.cancel)
        p = st.get("progress") or {}
        # Row 498 (R861 d): the restore's own end state. Anything but "done" (a pause or cancel from the task manager or the
        # Settings controls) restored only part of the files, so the item is never "done" and the restore is incomplete.
        sub_state = str(st.get("state") or "")
        part_way = sub_state != "done"
        return {
            "sub_state": sub_state,
            "paused_part_way": part_way,
            "restored": p.get("restored", 0),
            "skipped": p.get("skipped", 0),
            # WHAT THE RESTORE TURNED AWAY travels too (2026-09-16). These three fields
            # were computed by the folder manager and dropped here, so the queue's
            # summary -- the artifact an operator reads after the run -- could not say
            # that a member failed its checksum and was NOT restored. It reached a
            # reader only through the dialog's recovered last-completed summary, which
            # R1 retires; without this the capability would have gone with it.
            "corrupt_refused": p.get("corrupt_refused", 0),
            "corrupt": list(p.get("corrupt") or []),
            "restored_unverified": p.get("restored_unverified", 0),
            # R780: restored but not listed in the backup's current manifest, per category name.
            "restored_unlisted": dict(p.get("restored_unlisted") or {}),
            # R779: what a restore refused because a link stood in the way. Category NAMES only
            # (fixed words such as wiki_dumps), never a path from the person's disk.
            "refused_symlinks": p.get("refused_symlinks", 0),
            "refused_categories": list(p.get("refused_categories") or []),
            # R784: a live folder that could not take its category here, ``{category: reason code}``
            # (fixed codes, never the path).
            "refused_targets": dict(p.get("refused_targets") or {}),
            "models_beside_another": bool(p.get("models_beside_another")),
            "models_same_name": p.get("models_same_name", 0),
            "models_same_name_list": list(p.get("models_same_name_list") or []),
            "refused_dest_links": p.get("refused_dest_links", 0),
            "refused_layout": p.get("refused_layout", 0),
            # Row 607 (R899) and row 613 (R904): model-cache files left out for their format, and members whose place lay
            # inside another category's live folder; each named by category and backup-relative name, never a live path.
            "refused_format_total": p.get("refused_format_total", 0),
            "refused_format": list(p.get("refused_format") or []),
            "refused_overlap": p.get("refused_overlap", 0),
            "refused_overlap_list": list(p.get("refused_overlap_list") or []),
            # Row 621: members not of their category's own shape, and members whose place lay in a reserved folder.
            "refused_shape": p.get("refused_shape", 0),
            "refused_shape_list": list(p.get("refused_shape_list") or []),
            "refused_reserved": p.get("refused_reserved", 0),
            "refused_reserved_list": list(p.get("refused_reserved_list") or []),
            # Models a closed folder of the live store may already hold; named by backup-relative name only.
            "refused_closed": p.get("refused_closed", 0),
            "refused_closed_list": list(p.get("refused_closed_list") or []),
            # Row 615: model weight files placed, whose contents were checked for format only.
            "hf_weights_restored": p.get("hf_weights_restored", 0),
            "incomplete": bool(p.get("incomplete")) or part_way,
            # R778: members that could not be read, with a fixed reason code each; the restore went on.
            "unread_total": p.get("unread_total", 0),
            "unread_folders": p.get("unread_folders", 0),
            "unread_by_why": dict(p.get("unread_by_why") or {}),
            "unread": list(p.get("unread") or []),
            # Placed, but not called verified: changed when read again from the live name, or not read again (with a
            # fixed reason code each); and the temp files counted beside the copies (row 731: old ones are swept, see below).
            "changed_after_placing": p.get("changed_after_placing", 0),
            "changed_after_placing_list": list(p.get("changed_after_placing_list") or []),
            "placed_not_read_back": p.get("placed_not_read_back", 0),
            "placed_not_read_back_list": list(p.get("placed_not_read_back_list") or []),
            "placed_not_read_back_by_why": dict(p.get("placed_not_read_back_by_why") or {}),
            "leftover_temps": p.get("leftover_temps", 0),
            "leftover_temp_bytes": p.get("leftover_temp_bytes", 0),
            # Row 731 (R950): leftover temp files found before the copies, removed by the sweep, and kept by fixed reason.
            "leftover_temps_before": p.get("leftover_temps_before", 0),
            "leftover_temp_bytes_before": p.get("leftover_temp_bytes_before", 0),
            "leftover_temps_removed": p.get("leftover_temps_removed", 0),
            "leftover_temp_bytes_removed": p.get("leftover_temp_bytes_removed", 0),
            "leftover_temps_kept_by_why": dict(p.get("leftover_temps_kept_by_why") or {}),
            # Folders whose temp files could not be looked at (a count of folders; their files are in no count above).
            "leftover_temp_folders_unread_by_why": dict(p.get("leftover_temp_folders_unread_by_why") or {}),
            # Row 747: folders the count at the END could not look at (``leftover_temps`` is then a lower bound).
            "leftover_temp_folders_uncounted_by_why": dict(p.get("leftover_temp_folders_uncounted_by_why") or {}),
        }

    def _run_newsletters(self, item: dict) -> dict:
        from src.ingest.import_job import get_import_manager

        mgr = get_import_manager()
        # queued=True: this item runs INSIDE the exclusive window this run already opened,
        # so it must not stand aside for it. Drop this and the item parks on its own run's
        # window while _await() below waits on the item -- the queue hangs.
        mgr.start(item["path"], queued=True)
        st = self._await(mgr.status, mgr.cancel)
        # Row 498 (R861 d): a newsletter import paused or cancelled from the task manager stored only part of the folder.
        sub_state = str(st.get("state") or "")
        return {"tally": st.get("tally") or {}, "sub_state": sub_state, "paused_part_way": sub_state != "done"}

    # -- reporting ---------------------------------------------------------- #
    @staticmethod
    def _stage_rows(
        items: list[dict], live: dict | None, tuning_done: bool, run_state: str
    ) -> list[dict]:
        """The FOUR stage rows (Q202 = a), each with its own measured progress.

        WHAT EACH ROW COUNTS, and why it is not the live phase. ``done``/``total``
        are ITEM STATES -- an item is either committed or it is not -- which are
        unambiguous and survive a poll landing anywhere. The live phase is used for
        ONE thing: saying which row is running right now, and supplying its label.
        Nothing in a stage row rests on where run_restore's post-swap housekeeping
        is filed (``_PHASE_STAGE_AMBIGUOUS``), which is the straddle `S04-02` §6
        says this slice may not decide.

        ``measured`` is the honesty flag the renderer keys on: a row whose progress
        is genuinely countable carries numbers, and a row whose work publishes no
        counter carries ``measured: false`` with a ``reason``. It must render
        indeterminate there -- never a percentage of something nobody counted.
        """
        walking = [it for it in items if it.get("kind") in STAGE_WALKING_KINDS]
        total = len(walking)
        # An item that FAILED, was cancelled, was discarded or was INTERRUPTED neither
        # passed the stage nor is still waiting for it. Reported on its own, so the
        # denominator is never quietly shrunk to make the row read complete
        # (anti-capping, one row down).
        #
        # "interrupted" belongs here and was missing: it is the state a killed run's
        # own item carries on the next boot, and leaving it out meant a dead run's item
        # counted in NEITHER done nor failed -- the row read `pending`, which is what an
        # ordinary run still working through its queue reads, so "the app died, nothing
        # more will happen" and "one still to go" were the same picture.
        failed_items = [
            it for it in walking
            if it.get("state") in ("error", "cancelled", "discarded", "interrupted")
        ]
        failed_ids = {id(it) for it in failed_items}
        # Row 837: an item whose outcome is unknown (``outcome_unknown``) is counted on its own, never under "failed": it
        # may be in the corpus. It still counts once per row and never as passed, so done + failed + unknown <= total.
        unknown = sum(1 for it in failed_items if outcome_unknown(it))
        failed = len(failed_items) - unknown
        # EVERY ITEM COUNTS ONCE PER ROW. A discarded item can carry `stage_reached >= 2`
        # (it really did verify and merge, before the group was thrown away), and the
        # first version of this counted it as passed_1 AND as failed -- so `done +
        # failed` could exceed `total`, which is not a thing a reader can make sense of.
        # The failed count is where a discarded item's story is told.
        passed_1 = sum(
            1
            for it in walking
            if id(it) not in failed_ids
            and (
                it.get("state") in _PASSED_STATES or it.get("state") == "staged"
                or (isinstance(it.get("stage_reached"), int)
                    and it["stage_reached"] >= STAGE_MERGE_SWAP)
            )
        )
        # "done" OR "skipped", and never "staged". A `staged` item has merged into a
        # working copy that nothing has swapped in, so counting it here would claim the
        # corpus change the state's own label denies. A SKIPPED item is the opposite
        # case and belongs here: it was skipped precisely BECAUSE the backup is already
        # in the corpus (`find_completed_import` reads the live corpus by digest before
        # staging anything), which is the same fact this row reports.
        #
        # Counting only "done" also broke the ordinary FINISHED run, not just an exotic
        # one: the field log records 8 of 18 imports adding zero articles, so a skip is
        # the common case, and a run that ended with one read `done < total` with
        # `failed: 0` and a state of "pending" -- "more is coming" about a run that was
        # over. It also disagreed with `items_committed` in the same payload, which has
        # always counted ("done", "skipped"). Two facts about one thing, in one
        # response, saying different numbers.
        passed_2 = sum(1 for it in walking if it.get("state") in _PASSED_STATES)
        p = (live or {}).get("progress") if isinstance((live or {}).get("progress"), dict) else live
        live_stage = stage_for_phase((p or {}).get("phase"))
        live_phase = str((p or {}).get("phase") or "") or None

        # A run that ENDED without finishing is not "pending". `pending` says "not yet",
        # which is a claim about the future, and after an interrupted/stopped/failed run
        # there is no future without the operator starting a new import.
        #
        # The row reports the RUN'S OWN ending verbatim, in the same vocabulary the item
        # states use, so the dialog can label it with the strings it already ships in
        # twelve locales rather than growing four more for the same four words.
        _ENDED = frozenset({"interrupted", "error", "cancelled", "stopped"})

        def _state(n: int, done: int, tot: int) -> str:
            if live_stage == n:
                return "running"
            if tot and done >= tot:
                return "done"
            return run_state if run_state in _ENDED else "pending"

        rows: list[dict] = [
            {
                "n": STAGE_VERIFY_STAGE,
                "key": "verify_stage",
                "state": _state(STAGE_VERIFY_STAGE, passed_1, total),
                "done": passed_1,
                "total": total,
                "failed": failed,
                "unknown": unknown,
                "measured": True,
                "unit": "backups",
            },
            {
                "n": STAGE_MERGE_SWAP,
                "key": "merge_swap",
                "state": _state(STAGE_MERGE_SWAP, passed_2, total),
                "done": passed_2,
                "total": total,
                "failed": failed,
                "unknown": unknown,
                "measured": True,
                "unit": "backups",
            },
            {
                "n": STAGE_SEARCH_INDEX,
                "key": "search_index",
                # One pass for the whole run, so "done" is a fact and there is
                # nothing inside it to count: SQLite reports no progress for an FTS5
                # 'optimize', and a bar drawn over it would be invented.
                #
                # A run that ENDED as done/error/interrupted without this stage having
                # finished did not skip it and is not waiting for it: the process died
                # before or during the merge (the tail restored by _load_persisted, or a
                # kill mid-item). "pending" there says "not yet" about a run that is
                # over -- the same claim the rows above stopped making.
                "state": (
                    "running"
                    if live_stage == STAGE_SEARCH_INDEX
                    else (
                        "done"
                        if tuning_done
                        else ("interrupted" if run_state in ("done", "error", "interrupted") else "pending")
                    )
                ),
                "done": 1 if tuning_done else 0,
                "total": 1,
                "measured": False,
                "reason": (
                    "SQLite publishes no progress for a search-index merge, so this "
                    "stage reports that it is running and when it finished, never how "
                    "far through it is"
                ),
                # Ruling item 15 makes Stop immediate and this stage is skipped by it,
                # so a stopped run correctly never reaches its own end.
                "skipped": run_state == "stopped" and not tuning_done,
            },
            {
                "n": STAGE_REINDEX,
                "key": "reindex",
                # Deliberately NOT measured here. This stage outlives the run (it is
                # a separate, resumable job with its own durable cursor), so the queue
                # would be reporting on work it does not own. The endpoint that DOES
                # own it is named instead -- a number invented here would be stale the
                # moment the dialog closed.
                "state": "external",
                "measured": False,
                "reason": (
                    "the re-index is a separate resumable job that continues after "
                    "this run and across a restart; its progress is read from the "
                    "job itself"
                ),
                "reads": "/api/backup/reindex-backlog/resume/status",
            },
        ]
        if live_phase:
            for r in rows:
                if r["n"] == live_stage:
                    r["phase"] = live_phase
                    # Named so a reader is never told the stage boundary is settled
                    # where it is not (S04-02 §6).
                    r["phase_stage_is_exact"] = live_phase not in _PHASE_STAGE_AMBIGUOUS
        return rows

    def status(self) -> dict:
        """The whole run: every item with its own identity and outcome, plus the
        live sub-job progress for the one in flight.

        The per-item ELAPSED times are real measurements. No ETA for the run as a
        whole is emitted: the items are different kinds of work over different
        units, so extrapolating one from the other would be a fabricated number --
        ``time_left`` carries what is measured instead (``import_progress``)."""
        with self._lock:
            items = [dict(it) for it in self._items]
            cursor = self._cursor
            live = self._live
            state = self._state
            started, ended = self._started_at, self._ended_at
            paused = self._collection_paused
            window_failed = self._collection_window_failed
            corpus_check = self._corpus_check
            safety_copies = self._safety_copies
            left_out = [dict(lo) for lo in self._left_out]
            tuned = self._tuned
            tuning_done = self._tuning_done
            past_import = self._past_import
            run_id = self._run_id
            k = self._checkpoint_k
            open_group = len(self._group.item_ids) if self._group is not None else 0
        if state != "running":
            # THE K THE NEXT RUN WILL USE, whenever no run is in flight (2026-09-26, I5).
            # `_checkpoint_k` is captured at a run's START so an operator changing the
            # setting mid-run cannot split a group -- but between runs that captured
            # value is the LAST run's, and the dialog's checkpoint sentence read it: an
            # operator who set 1 was still told "once every 3 backups". Resolved the
            # same way `_drive` resolves it, so the sentence and the run cannot differ.
            k = import_checkpoint_k()
        now = time.time()
        for it in items:
            s, e = it.get("started_at"), it.get("ended_at")
            it["elapsed_s"] = round((e or now) - s, 1) if s else None
            # WHETHER the four stages even apply to this item, beside WHERE it is in
            # them. Without the first, a `stage: null` on a large-data restore is
            # indistinguishable from a corpus backup whose phase we failed to read --
            # one is a kind that has no such lifecycle, the other is a gap.
            it["stage_applicable"] = it.get("kind") in STAGE_WALKING_KINDS
            it["stage"] = it.get("stage_reached") if it["stage_applicable"] else None
        # An item whose own work is FINISHED, which at K > 1 includes one that has
        # merged into the carried working copy: the queue really has walked past it,
        # and a bar that stalled while three backups merged would be as wrong as one
        # that claimed a corpus change. What has actually reached the corpus is the
        # separate `items_committed` below, so the two facts stay two facts.
        done = sum(1 for it in items if it["state"] in ("done", "skipped", "staged"))
        committed = sum(1 for it in items if it["state"] in ("done", "skipped"))
        staged = sum(1 for it in items if it["state"] == "staged")
        # "Collection is paused" is only said while no restore of this run has told the opposite: a restore that copied
        # the corpus while a collection pass was still running (or that could not look) recorded it (``collector_exit``).
        # The running item is read from the wait's own answer, not its summary, which does not exist until the swap.
        exit_unconfirmed = _exit_unconfirmed(items, collector_exit.last_answer() if state == "running" else None)
        # The wait itself, while it is happening: up to ten minutes the phase bar sits on one stage. ``elapsed_s`` is
        # measured here, from the wait's own start, and the bound is the wait's own.
        waiting = collector_exit.wait_state() if state == "running" else None
        exit_wait = (
            {"elapsed_s": round(max(0.0, now - waiting["since"]), 1), "bound_s": waiting["bound_s"], "still": waiting["still"]}
            if waiting
            else None
        )
        # Row 823: the swap's wait for another job that is still writing to the corpus (row 819's long swap), the same way:
        # how long since the swap began, on the server's clock. ``swap_wait`` is a heartbeat, so a wait that ended is None.
        swap_waiting = swap_wait.wait_state() if state == "running" else None
        swap_wait_info = {"elapsed_s": round(max(0.0, now - swap_waiting["since"]), 1)} if swap_waiting else None
        if swap_wait_info is not None and swap_waiting and swap_waiting.get("holder_labels"):
            # row 833: what it waits for, as job labels the app already shows (locale keys); never a raw thread or lease name
            swap_wait_info["holder_labels"] = list(swap_waiting["holder_labels"])
        # Row 1110: while the run waits for background work the operator started (or an export, a rebuild, an app job that has
        # not reached its safe point yet): since when, on the server's clock, and the job labels the app already shows.
        writer_waiting = writer_wait.wait_state() if state == "running" else None
        writer_wait_info = (
            {"elapsed_s": round(max(0.0, now - writer_waiting["since"]), 1), "labels": list(writer_waiting["labels"])}
            if writer_waiting
            else None
        )
        steps_done, steps_total = import_progress.run_steps(items, tuning_done)
        with self._lock:
            # A group thrown away takes finished backups back; the count a person has seen stays (row 1663).
            if self._steps_shown[0] != run_id or not items:
                self._steps_shown = (run_id, 0)
            steps_done = max(steps_done, min(self._steps_shown[1], steps_total))
            self._steps_shown = (run_id, steps_done)
        time_left = None
        if state == "running" and 0 <= cursor < len(items) and items[cursor].get("kind") == "corpus" and isinstance(live, dict):
            p = live["progress"] if isinstance(live.get("progress"), dict) else live
            run = runlog.active()
            # Read for this backup's own run only: the one before it had another size.
            size, past = past_import[1:] if past_import and run is not None and past_import[0] == run.run_id else (None, None)
            time_left = import_progress.time_left(p, past, size)
        # R835: the folder the copies are in, for the screen only: added here at read time, never stored with the run (the
        # queue file can travel in a diagnostic bundle or field data) and never logged.
        if isinstance(safety_copies, dict) and ((safety_copies.get("leftovers") or {}).get("count") or 0) > 0:
            with suppress(Exception):
                safety_copies = {**safety_copies, "folder": str(data_dir())}
        return {
            # R833: the run's own safety copy (removed when no item reached its swap, else kept with the reason) and the
            # safety copies in the data folder by count and total size.
            "safety_copies": safety_copies,
            # Row 1231: the backups this run left out at its start because their passphrase does not open them (by name,
            # with the reason), so the person can import them again with the right one. Empty when none was left out.
            "left_out": left_out,
            "stages": self._stage_rows(items, live, tuning_done, state),
            "state": state,
            "items": items,
            "cursor": cursor,
            "current": items[cursor] if 0 <= cursor < len(items) else None,
            "live": dict(live) if isinstance(live, dict) else None,
            "items_done": done,
            "items_total": len(items),
            # COMMITTED vs STAGED, at any moment (the 2026-08-08 checkpoint entry).
            # At the default K = 1 `staged` is always 0 and `items_committed` equals
            # `items_done`, so this says nothing new until an operator chooses to
            # trade durability for time -- and then it says exactly what that trade
            # is costing them right now.
            "items_committed": committed,
            "items_staged": staged,
            "checkpoint": {
                "k": k,
                "open_group_items": open_group,
                # Stated rather than left for the reader to derive from K: at K = 1
                # there is nothing to explain, and above it the sentence IS the
                # disclosure of what a Stop or a crash would cost.
                "note": (
                    "Every backup is written to your corpus as soon as it finishes."
                    if k <= 1
                    else (
                        f"Backups are written to your corpus once every {k}. Until "
                        "that happens their merges live in a working copy that a "
                        "Stop, a failure or a crash discards — they would need "
                        "importing again."
                    )
                ),
            },
            # STAGES, for anything that draws a BAR. Items alone reach "all done" while
            # the run is still working -- the search-index merge is a real final stage
            # inside the same exclusive window, and on a large corpus it is minutes of
            # it. A bar at 100% beside a run that is still holding the machine is the
            # kind of number this project does not publish, so the denominator counts
            # the stage that is actually left. The item COUNT above is untouched: it was
            # never wrong, it just is not the whole run.
            "stages_done": done + (1 if tuning_done else 0),
            "stages_total": len(items) + 1,
            # The same run in finer steps (row 1663): a backup counts the steps inside it, so one large backup moves.
            "steps_done": steps_done,
            "steps_total": steps_total,
            # What is known about the time: the step under way, and an earlier import to compare with. None when no backup
            # is being imported right now. There is no figure for the whole backup (``import_progress``).
            "time_left": time_left,
            "started_at": started,
            "ended_at": ended,
            "elapsed_s": round((ended or now) - started, 1) if started else None,
            "collection_paused": paused,
            # True when a restore of this run copied the corpus without having confirmed that collection had left it
            # (a pass was still running after the wait, or the scheduler could not be read). The dialog then does not
            # say collection is paused.
            "collection_exit_unconfirmed": exit_unconfirmed,
            # While the restore waits for a collection pass to finish before it copies the corpus: how long, out of how
            # long, and what is still running. None otherwise.
            "collection_exit_wait": exit_wait,
            # While the swap waits for another job to finish writing before the import is put in place (row 823): how long
            # it has waited. None otherwise.
            "swap_wait": swap_wait_info,
            # Row 1110: while the run waits for other work to finish before an import (it goes on by itself). None otherwise.
            "writer_wait": writer_wait_info,
            # True when the run could not pause collection at all (the exclusive window failed to open). Not the same as
            # "unconfirmed": nothing was paused, so nothing was waited for either.
            "collection_window_failed": window_failed,
            # What the one post-run tuning pass actually managed (FTS segment merge +
            # planner statistics). None while the run is still going; a False half is
            # reported as such rather than quietly presented as done.
            "tuned": dict(tuned) if isinstance(tuned, dict) else None,
            # R827 R7(a): the whole-file check of the live corpus a scoped checkpoint left owed. None when nothing was
            # owed; "failed" names the run's safety copy (file name only) as the state to return to.
            "corpus_check": dict(corpus_check) if isinstance(corpus_check, dict) else None,
            # Stated so the UI can say it rather than the user having to infer it
            # (ruling item 12).
            "collection_note": _collection_note(state, exit_unconfirmed, window_failed, paused, exit_wait is not None),
        }

    def clear(self) -> dict:
        """Forget a FINISHED run (so the dialog can start clean). Refuses while one
        is in flight -- clearing a live run would orphan its worker."""
        with self._lock:
            if self._state == "running":
                raise RuntimeError("An import is still running.")
            self._items = []
            self._left_out = []  # row 1231: a forgotten run names no backups it left out
            self._cursor = -1
            self._state = "idle"
            self._started_at = self._ended_at = None
            self._save()
            return self.status()


_MANAGER: ImportQueueManager | None = None
_MANAGER_LOCK = threading.Lock()

#: Row 837: the causes that make an "interrupted" item's outcome UNKNOWN (rows 832, 836; set in ``_load_persisted``): the app
#: stopped before the result was recorded, so the save may or may not have landed. The page reads the same two
#: (``app-backup.js`` ``_UX_IM_UNKNOWN_CAUSES``).
UNKNOWN_OUTCOME_CAUSES = frozenset({"commit-not-recorded", "app-stopped-before-commit-recorded"})


def outcome_unknown(item: dict) -> bool:
    """True for an item a restart left undecided: counted as "unknown", never as failed (row 837)."""
    cause = item.get("discarded_cause")
    # A damaged queue file can hold anything here: a list or a dict is not hashable, and is no known cause (counted as failed).
    return item.get("state") == "interrupted" and isinstance(cause, str) and cause in UNKNOWN_OUTCOME_CAUSES


def _live_corpus_identity() -> tuple[int, int] | None:
    """(st_dev, st_ino) of the live corpus file, or None when it cannot be read (``merge._live_file_identity``)."""
    try:
        from src.backup.merge import _live_file_identity

        return _live_file_identity()
    except Exception:  # noqa: BLE001 - unread is no identity
        return None


def _current_copy_seq() -> int | None:
    """The safety copies' last serial (``own_net.current_seq``), or None when it cannot be read."""
    try:
        from src.backup import own_net

        return own_net.current_seq()
    except Exception:  # noqa: BLE001 - unread is no serial
        return None


def _corpus_checked_whole(checked_ident: tuple[int, int] | None) -> bool:
    """Whether the corpus now live passed a whole-file check (R827) IN THIS FILE STATE: the positive evidence the
    safety-copy mark needs (row 428, R843). Never inferred from the run's state.

    Two facts, both required. (1) ``checked_ident``: the live file's (st_dev, st_ino) recorded by this run right after a
    whole-file check passed on it -- a whole-file-checked activation (its report's ``verification.file_check == "full"``
    and ``file_ok``) or the owed check passing (``_check_owed_corpus``) -- and it must equal the live file's identity now,
    so a pass on an earlier state, or a file replaced since, never counts; a run that checked nothing whole has none.
    (2) No activation record:
    the activation record of R827 R7(a) (``merge.unverified_activation``). It is written durably before
    every activation checked only on the tables it wrote (``merge.py`` ``_note_unverified_activation``), and removed only
    when a whole-file check passed on the corpus in place: by a whole-file-checked activation after its swap
    (``_clear_unverified_activation()`` beside ``_carry_and_swap``) or by the owed check passing
    (``check_live_after_scoped_activation``, ``qc == "ok" and not fk``). So no record means the live file state passed a
    whole-file check. A record that is present, unreadable, or cannot be read at all is not that evidence."""
    if checked_ident is None or _live_corpus_identity() != checked_ident:
        return False
    try:
        from src.backup.merge import unverified_activation

        return unverified_activation() is None
    except Exception:  # noqa: BLE001 - an unread record is no evidence: the mark stays where it was
        return False


def _corpus_check_for_status(got: dict) -> dict:
    """The check's outcome as the status shows it: the safety net by FILE NAME only (it lives in the data folder;
    a full path would put the operator's folder layout in every status read)."""
    out: dict[str, Any] = {"state": got.get("state")}
    net = got.get("safety_net")
    if isinstance(net, str) and net:
        out["safety_net"] = Path(net).name
    if got.get("reason"):
        out["reason"] = str(got["reason"])
    findings = got.get("findings")
    if isinstance(findings, dict):
        # named findings with a count (Plan 2026-11-24): a foreign-key-only finding latches nothing, so it is kept here
        try:
            fk_count = int(findings.get("foreign_key_violations") or 0)
        except (TypeError, ValueError):
            fk_count = -1  # a record that does not say a count: shown as unknown, never as zero
        out["findings"] = {"quick_check": str(findings.get("quick_check") or "")[:16], "foreign_key_violations": fk_count}
    return out


def corpus_check_for_field_data() -> dict:
    """The whole-file check owed or done after scoped import activations (R827 R7(a), R830), for Field data: the last
    run's outcome as the status shows it and the owed-check record, if any, with its named findings and counts. File
    names only, never a path; a few hundred bytes."""
    from src.backup.merge import unverified_activation

    with _MANAGER_LOCK:
        mgr = _MANAGER
    last = None
    if mgr is not None:
        with mgr._lock:
            last = dict(mgr._corpus_check) if isinstance(mgr._corpus_check, dict) else None
    record = unverified_activation()
    owed = None
    if isinstance(record, dict):
        # Bounded field by field (Field data files stay under 200 KB): a timestamp is 40 characters at most and a file
        # name 255, whatever a damaged or hand-edited record holds; the findings are a fixed pair of counts.
        owed = {k: record[k][:40] for k in ("since", "failed_at") if isinstance(record.get(k), str)}
        net = record.get("safety_net")
        owed["safety_net"] = Path(net).name[:255] if isinstance(net, str) and net else None
        if isinstance(record.get("findings"), dict):
            owed["findings"] = _corpus_check_for_status({"findings": record["findings"]}).get("findings")
    if isinstance(last, dict):
        last = {k: (v[:255] if isinstance(v, str) else v) for k, v in last.items() if k in ("state", "safety_net", "reason", "findings")}
    return {"last_run": last, "owed": owed}


#: Row 824: the most queue items the diagnostics carry (newest kept). A queue is the list one start was given; the field's
#: longest seen held a few dozen.
_DIAG_ITEMS_MAX = 200


def _item_for_diagnostics(position: int, it: dict) -> dict:
    """One queue item as numbers and the app's own one-word tokens: never its label, path, error or reason text."""
    sm_raw = it.get("summary")
    sm: dict = sm_raw if isinstance(sm_raw, dict) else {}
    rep_raw = sm.get("report")
    rep: dict = rep_raw if isinstance(rep_raw, dict) else {}

    def num(v: Any) -> int | float | None:
        return v if isinstance(v, int | float) and not isinstance(v, bool) else None

    return {
        "position": position,
        "kind": it.get("kind"),
        "state": it.get("state"),
        "stage_reached": num(it.get("stage_reached")),
        "started_at": num(it.get("started_at")),
        "ended_at": num(it.get("ended_at")),
        "has_error": bool(it.get("error")),
        "discarded_cause": it.get("discarded_cause") if it.get("state") in ("discarded", "interrupted") else None,
        "held": bool(sm.get("held")),
        "skipped": sm.get("skipped") if isinstance(sm.get("skipped"), str) else None,
        "in_open_checkpoint_group": bool(sm.get("in_open_checkpoint_group")),
        "committed": rep.get("committed") if isinstance(rep.get("committed"), bool) else None,
        "refused": bool(rep.get("refused")),
        "incomplete": bool(sm.get("incomplete")),
        "articles_merged": num(rep.get("articles_merged")),
        # The item's run journal (run-journal.json names the same id), so the two records can be read side by side.
        "run_id": _journal_run_id(it),
    }


def queue_state_for_diagnostics() -> dict:
    """Row 824: the import queue's state for the Diagnostics zip: the run's state and times, the checkpoint size, and each
    item's state and outcome as numbers and one-word tokens (``_item_for_diagnostics``). Never a label, a path or a message.
    Never raises past a stated ``unread``.

    Read through the manager, built here if this process has none yet (correctness read): building it is what settles a dead
    run's items (``_load_persisted``) and marks their journals, so a bundle taken before the first status call never reads the
    queue file's "staged" as it was left. The manager is built at boot as well (``src/api/main.py``); building it reads one
    JSON file and opens no database."""
    try:
        mgr = get_import_queue()
        with mgr._lock:
            items = [dict(it) for it in mgr._items]
            head = {"state": mgr._state, "started_at": mgr._started_at, "ended_at": mgr._ended_at,
                    "checkpoint_k": mgr._checkpoint_k if mgr._state == "running" else import_checkpoint_k(),
                    # row 1231: how many backups the run left out at its start (a count, never a name)
                    "left_out_total": len(mgr._left_out)}
    except Exception as exc:  # noqa: BLE001 - the rest of the zip is written whatever this reads
        return {"unread": type(exc).__name__}
    by_state: dict[str, int] = {}
    for it in items:
        st = str(it.get("state") or "unknown")
        by_state[st] = by_state.get(st, 0) + 1
    rows = [_item_for_diagnostics(i + 1, it) for i, it in enumerate(items)]
    return {
        **head,
        "items_total": len(items),
        "by_state": by_state,
        "items": rows[-_DIAG_ITEMS_MAX:],
        "items_not_shown": max(0, len(rows) - _DIAG_ITEMS_MAX),
    }


def get_import_queue() -> ImportQueueManager:
    """Process-wide singleton so the run is visible across requests + /api/jobs."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = ImportQueueManager()
        return _MANAGER
