"""The P0 data-safety validation kit — the push-button acceptance run (S1.2).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY: the v0.2.0 tag is HELD on the maintainer's LIVE-corpus validation of the P0
data-safety set (backup/restore at scale · unlock-at-scale · collector RSS). No
sandbox can run the operator's real corpus, so this module makes that acceptance run
PUSH-BUTTON: one cancellable background job drives the real backup engine against
the operator's own live corpus, verifies it, probes a staged restore WITHOUT
touching the live corpus, reads the merged unlock + collector instrumentation, and
emits ONE report with a per-check verdict.

HONESTY (the whole point):
  * measurements only — NO composite quality score; the "summary" is a plain
    conjunction (did any check FAIL?), never a number to game;
  * NEVER a fabricated pass — a check that cannot run here reports
    ``not-measurable-here`` WITH the reason and the operator step that would
    measure it (a cold boot, a multi-day soak);
  * the verdicts test against the WRITTEN acceptance bars
    (``docs/product/SCALE_ROADMAP.md``), quoted into the report so it is
    self-describing;
  * it is UNABLE to corrupt or delete live data: the backup writes only to the
    operator's dest dir (guarded against overlapping the data dir) — its one touch
    of the live store is the engine's standard WAL checkpoint under the write lock,
    a content-preserving fold, never a replace/delete — and the restore is a STAGED
    probe + a dry-run merge PREVIEW (``commit=False`` — the restore never writes the
    live corpus at all), with every temp cleaned up; the live corpus is never
    replaced, deleted, or corrupted on any path;
  * the report is stamped with the backup-engine format + app version, so a later
    engine change (e.g. S3 adaptive volume sizing) makes a stale validation
    detectable.

The heavy work runs on the job thread (never the event loop); the backup already
owns writer-gate discipline and disk preflight. On cancel/finish the throwaway
restore staging is removed and a partial backup is cleaned (it can never be
mistaken for a complete one — the streaming engine writes no final manifest until
the set is whole).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import record_text, scrubbed, scrubbed_value
from src.paths import diagnostics_dir as _report_dir

_LOG = logging.getLogger("monitoring.p0_validation")

P0_VALIDATION_SCHEMA = "oo-p0-validation-1"

# The <2 s steady-state unlock bar (SCALE_ROADMAP P0.4). Not a constant in the
# unlock path — the acceptance target lives in the roadmap; we compare against it.
_UNLOCK_BAR_MS = 2000.0

# Below this corpus size the "bounded RAM" property of the streaming backup is
# trivially satisfied (a whole-corpus buffer would still be small), so peak RSS
# cannot DISCRIMINATE a streaming path from a materializing one. We report the
# numbers but mark the bounded-RAM sub-assessment not-measurable, never a pass on
# no evidence — the real proof needs the full-scale corpus.
_BOUNDED_RAM_MIN_CORPUS_MB = 2048.0

# A streaming backup's added RSS must not scale with the corpus. If the peak RSS
# DELTA (over the pre-backup baseline) reaches this fraction of the corpus size on
# a large corpus, RAM tracked the corpus — the OOM signature the bar forbids.
_BOUNDED_RAM_MAX_DELTA_FRACTION = 0.5

# Collector RSS "climbing" heuristic: flag when the peak pass RSS rises more than
# this many MB above the first pass. A SUSTAINED absolute rise is the OOM signature
# at any baseline (a +1.9 GB climb on a 4 GB baseline is a leak even though the
# RATIO is only 1.48x — an earlier ratio-AND gate hid exactly that case). A rise
# under the floor is treated as noise, not flagged. Stated in the report so the
# operator can judge from the per-pass numbers.
_COLLECTOR_CLIMB_ABS_MB = 512.0

_MIB = 1024 * 1024


def backup_engine_format() -> str:
    """The current backup container format, stamped into the report so a later
    engine change makes a stale validation detectable."""
    from src.backup.stream_backup import STREAM_KIND

    return STREAM_KIND


# --------------------------------------------------------------------------- #
#  The written acceptance bars (self-describing report; verbatim intent from
#  docs/product/SCALE_ROADMAP.md so the report never drifts from the doc silently)
# --------------------------------------------------------------------------- #
def _acceptance_bars() -> dict[str, str]:
    """The bar each check is judged against, stated as a PROPERTY rather than a size.

    These said "the maintainer's real 100 GB corpus" until 2026-08-03. No run has ever
    been at 100 GB: the v0.2.0 validation was 2,522 MiB and the 0.3 one was 15,699 MiB
    (794,333 articles). A bar naming a scale no run reaches makes every verdict read as
    though it cleared that scale — the recorded rule is that a verdict must map to the
    bar it actually tested, so the bar is now the property being tested (RAM does not
    scale with the corpus) and the report's own ``measurements`` carry the size the run
    was at. The 5M-article framing was withdrawn to ~1M by the 2026-07-30 ruling for the
    same reason: the bar was never the number, it was real field data at whatever scale
    the app genuinely reaches.
    """
    return {
        "p0_1_backup": (
            "The oo-volumes-2 streaming backup completes with BOUNDED RAM end to "
            "end (no plaintext corpus snapshot, no zip, banded parity) — RAM must "
            "not scale with the corpus. Acceptance: the maintainer's real corpus "
            "backs up without OOM and the RSS delta stays flat as the corpus grows "
            "(compare the delta against corpus_bytes across runs, never a fixed MB)."
        ),
        "p0_1_verify": (
            "The backup VERIFIES: the volume manifest's Ed25519 signature matches its "
            "content, every data + parity volume checksum matches, and (with the "
            "passphrase) every volume stream-decrypts and its member checksums "
            "cross-check the signed envelope. The signature shows the content is "
            "unchanged since it was signed and names the key that signed it; the key "
            "travels in the same file, so it never shows who made the backup. "
            "Acceptance: verify reports ok with no bad volumes."
        ),
        "p0_2_restore": (
            "Restore streams member-by-member (bounded RAM), disk-preflights "
            "staging, and hands the artifact to the UNCHANGED additive merge. "
            "Acceptance: the maintainer's real backup imports on a FRESH INSTALL — "
            "which is the only case that exercises what the merge carries, because "
            "a self-restore reads every row as a duplicate. Here: a staged "
            "round-trip + a dry-run merge PREVIEW proves the machinery end to end, "
            "with the live corpus only ever read; the fresh-install half is the "
            "committed import, still owed."
        ),
        "p0_3_collector": (
            "Flat RSS across recycled collection passes; the memory guard pauses "
            "(never dies) under injected pressure. Acceptance: a multi-day live "
            "soak shows flat RSS and no OOM."
        ),
        "p0_4_unlock": (
            "Steady-state unlock < 2 s on the operator's full corpus; any long "
            "phase visible and honest. Acceptance: a COLD boot (a fresh process) "
            "on the full corpus unlocks under the 2 s bar. Which shutdown preceded "
            "it decides what was measured, so the report states it: a CLEAN "
            "shutdown checkpoints and REMOVES the -wal, so that boot measures "
            "steady-state unlock with no WAL to replay; WAL recovery — the phase "
            "that grows with the corpus — is only exercised after an UNCLEAN end."
        ),
    }


# --------------------------------------------------------------------------- #
#  RSS sampler (bounded-RAM evidence for the backup/restore windows)
# --------------------------------------------------------------------------- #
class _RssSampler:
    """Samples this process's RSS on a background thread for the duration of a
    ``with`` block, tracking the peak. All fields None when psutil is absent — a
    missing reading is reported honestly, never a fabricated 0."""

    def __init__(self, interval_s: float = 0.5) -> None:
        self._interval = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.baseline_mb: float | None = None
        self.peak_mb: float | None = None
        self._proc: Any = None

    def _rss_mb(self) -> float | None:
        try:
            if self._proc is None:
                import psutil

                self._proc = psutil.Process()
            return round(self._proc.memory_info().rss / _MIB, 1)
        except Exception:  # noqa: BLE001 - RSS is best-effort; degrade to None
            return None

    def _run(self) -> None:
        while not self._stop.is_set():
            v = self._rss_mb()
            if v is not None:
                self.peak_mb = v if self.peak_mb is None else max(self.peak_mb, v)
            self._stop.wait(self._interval)

    def __enter__(self) -> "_RssSampler":
        self.baseline_mb = self._rss_mb()
        self.peak_mb = self.baseline_mb
        self._thread = threading.Thread(
            target=self._run, name="p0-rss-sampler", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    @property
    def delta_mb(self) -> float | None:
        if self.peak_mb is None or self.baseline_mb is None:
            return None
        return round(max(0.0, self.peak_mb - self.baseline_mb), 1)


def _ram_bounded_assessment(
    delta_mb: float | None, corpus_mb: float
) -> tuple[str, str]:
    """Return (verdict, note) for the bounded-RAM property from the peak RSS delta.

    ``bounded`` / ``unbounded`` / ``not-measurable`` — pure, so it is unit-tested
    without touching psutil or the backup path."""
    if delta_mb is None:
        return (
            "not-measurable",
            "peak RSS could not be sampled (psutil unavailable), so the "
            "bounded-RAM property is unproven here — the backup's completion and "
            "verification still stand.",
        )
    if corpus_mb < _BOUNDED_RAM_MIN_CORPUS_MB:
        return (
            "not-measurable",
            f"corpus is {corpus_mb:.0f} MB (< {_BOUNDED_RAM_MIN_CORPUS_MB:.0f} MB): "
            "bounded RAM is trivially satisfied at this size and cannot discriminate "
            "a streaming path from a materializing one — the acceptance run needs "
            "the full-scale corpus.",
        )
    limit = corpus_mb * _BOUNDED_RAM_MAX_DELTA_FRACTION
    if delta_mb >= limit:
        return (
            "unbounded",
            f"peak RSS grew {delta_mb:.0f} MB (>= {_BOUNDED_RAM_MAX_DELTA_FRACTION:g}"
            f"x the {corpus_mb:.0f} MB corpus) — RAM scaled with the corpus, the OOM "
            "signature the bounded-RAM bar forbids.",
        )
    return (
        "bounded",
        f"peak RSS grew only {delta_mb:.0f} MB over a {corpus_mb:.0f} MB corpus — "
        "RAM did not scale with the corpus.",
    )


# --------------------------------------------------------------------------- #
#  Input safety: the dest dir must never overlap the live data dir
# --------------------------------------------------------------------------- #
def validate_dest_dir(dest_dir: str | Path) -> Path:
    """Resolve + guard the operator-supplied backup destination.

    Refuses (ValueError) a dest that IS, contains, or lives inside the data dir —
    the backup writes volumes there, and pointing it at the live store risks
    interleaving backup files with the corpus/state. A clean, separate directory
    (ideally an external drive) is the only safe target. The parent must exist and
    be writable so the job fails loudly up front, never mid-write."""
    from src.paths import data_dir

    if not str(dest_dir).strip():
        raise ValueError("a destination directory is required")
    dest = Path(dest_dir).expanduser().resolve()
    dd = data_dir().resolve()
    if dest == dd or dd in dest.parents or dest in dd.parents:
        raise ValueError(
            f"the backup destination {dest} overlaps the live data directory "
            f"{dd} — choose a separate, empty directory (ideally an external "
            "drive) so backup files never mix with the live corpus."
        )
    # The backup does mkdir(parents=True); the honest preflight is that the nearest
    # EXISTING ancestor is a writable directory (a bad mount / read-only drive fails
    # loudly here, up front, never mid-write).
    anchor = dest
    while not anchor.exists() and anchor != anchor.parent:
        anchor = anchor.parent
    if not anchor.exists() or not anchor.is_dir():
        raise ValueError(f"no existing directory to create the destination under: {dest}")
    if not os.access(anchor, os.W_OK):
        raise ValueError(f"the destination location is not writable: {anchor}")
    return dest


# --------------------------------------------------------------------------- #
#  P0.1 — backup (+ incremental refresh) + verify
# --------------------------------------------------------------------------- #
def _exception_text(exc: BaseException, passphrase: str) -> str:
    """What a caught exception says, for a report: ``Name: message`` with the passphrase taken out of it, and every
    other one the process holds (the backup's key is not always the corpus's).

    The four checks that are handed the passphrase (the backup, its refresh, the verify and the restore
    probe) catch whatever the engine raises and write its words into the report, which is a file the debug
    bundle carries and, in a release run, the run's state file and report. Nothing in the engine puts the
    passphrase in a message today; this is the net where the text is MADE, so a message that did cannot
    reach any of those. Done on the text, never on the finished report: a report holds verdicts (``pass``,
    ``fail``) that code and the panel compare, and an exact-match scrub of a short passphrase (``a``,
    ``pass``) would rewrite them. A text that cannot be checked is the exception's class and none of its
    words."""
    return record_text(exc, passphrase, typed=True)


def _check_backup(
    ctx: Any,
    dest_dir: Path,
    passphrase: str,
    *,
    include_newsletters: bool,
    measure_incremental: bool,
) -> tuple[dict, dict]:
    """Drive the streaming backup (once, plus an optional incremental refresh) and
    then verify it. Returns (backup_check, verify_check). The passphrase never
    enters either dict."""
    from src.backup.artifact import write_volume_backup
    from src.backup.stream_backup import verify_stream_backup

    bars = _acceptance_bars()

    def _progress(p: dict) -> None:
        with contextlib.suppress(Exception):
            ctx.set_progress(detail=f"backup: {p.get('phase', '')}")

    # ---- full backup, sampling RSS across the run --------------------------- #
    t0 = time.monotonic()
    summary: dict | None = None
    err: str | None = None
    with _RssSampler() as rss:
        try:
            summary = write_volume_backup(
                dest_dir,
                passphrase,
                include_newsletters=include_newsletters,
                should_stop=lambda: ctx.stopping,
                progress_cb=_progress,
            )
        except Exception as exc:  # noqa: BLE001 - a backup fault is a measured FAIL
            err = _exception_text(exc, passphrase)
    backup_wall_s = round(time.monotonic() - t0, 3)

    corpus_bytes = int((summary or {}).get("corpus_bytes") or 0)
    corpus_mb = corpus_bytes / _MIB
    ram_verdict, ram_note = _ram_bounded_assessment(rss.delta_mb, corpus_mb)

    # ---- optional incremental refresh (proves changed-volume re-emit) ------- #
    incremental: dict | None = None
    if summary is not None and measure_incremental and not ctx.stopping:
        try:
            it0 = time.monotonic()
            s2 = write_volume_backup(
                dest_dir,
                passphrase,
                include_newsletters=include_newsletters,
                should_stop=lambda: ctx.stopping,
                progress_cb=_progress,
            )
            incremental = {
                "wall_s": round(time.monotonic() - it0, 3),
                "volumes": s2.get("volumes"),
                "volumes_reused": s2.get("volumes_reused"),
                "volumes_emitted": s2.get("volumes_emitted"),
                "bytes_reused": s2.get("bytes_reused"),
                "bytes_emitted": s2.get("bytes_emitted"),
                "note": (
                    "a second pass against the same destination with no corpus "
                    "change should reuse most volumes (checksum-compared, never "
                    "size/mtime) — the changed-volume re-emit property."
                ),
            }
        except Exception as exc:  # noqa: BLE001 - a bonus measurement; record the fault, never hide it
            # A cancel during the refresh is not a fault; anything else is recorded so a
            # real changed-volume-re-emit failure is visible (not None-as-if-not-attempted).
            if not ctx.stopping:
                incremental = {
                    "error": _exception_text(exc, passphrase),
                    "note": "the incremental refresh pass raised; the full backup + verify still stand.",
                }

    backup_measurements = {
        "duration_s": backup_wall_s,
        "baseline_rss_mb": rss.baseline_mb,
        "peak_rss_mb": rss.peak_mb,
        "peak_rss_delta_mb": rss.delta_mb,
        "corpus_bytes": corpus_bytes,
        "corpus_encrypted": (summary or {}).get("corpus_encrypted"),
        "volumes": (summary or {}).get("volumes"),
        "volumes_reused": (summary or {}).get("volumes_reused"),
        "volumes_emitted": (summary or {}).get("volumes_emitted"),
        "bytes_reused": (summary or {}).get("bytes_reused"),
        "bytes_emitted": (summary or {}).get("bytes_emitted"),
        "plaintext_bytes": (summary or {}).get("plaintext_bytes"),
        "gate_held_s": (summary or {}).get("gate_held_s"),
        "parity_available": (summary or {}).get("parity_available"),
        "resumed": (summary or {}).get("resumed"),
        "ram_bounded": {"verdict": ram_verdict, "note": ram_note},
        "incremental_refresh": incremental,
        "notes": (summary or {}).get("notes") or [],
    }

    if err is not None:
        # A cooperative cancel surfaces as VolumeStopped (should_stop fired), which
        # is a not-measurable outcome, NOT a data-safety FAIL. A genuine fault (no
        # cancel in flight) is a fail.
        cancelled = bool(ctx.stopping)
        backup_check = _verdict(
            "not-measurable" if cancelled else "fail",
            "the backup was cancelled before it completed."
            if cancelled
            else f"the streaming backup did not complete: {err}",
            backup_measurements,
            bars["p0_1_backup"],
        )
        verify_check = _verdict(
            "not-measurable",
            "the backup was cancelled." if cancelled else "no backup was produced, so there is nothing to verify.",
            {},
            bars["p0_1_verify"],
        )
        return backup_check, verify_check

    # The P0.1 bar IS bounded-RAM-at-scale. So a completed backup is only a PASS when RAM
    # was actually measured bounded; when it cannot be measured here (a sub-scale corpus
    # or no psutil) the SCALE bar is untestable, so the verdict is not-measurable-here —
    # never a 'pass' that over-reads as 'bounded RAM validated' (the honesty non-negotiable).
    # The backup's completion + verification are captured by the p0_1_verify check + the
    # measurements; a real fault already returned 'fail' above.
    if ram_verdict == "unbounded":
        backup_check = _verdict("fail", ram_note, backup_measurements, bars["p0_1_backup"])
    elif ram_verdict == "bounded":
        backup_check = _verdict(
            "pass", "the streaming backup completed with bounded RAM. " + ram_note,
            backup_measurements, bars["p0_1_backup"],
        )
    else:  # not-measurable
        backup_check = _verdict(
            "not-measurable",
            "the streaming backup completed and the volumes were written (verification is "
            "the separate P0.1-verify check), but the P0.1 scale bar — RAM that does not "
            "scale with the corpus — is not measurable at this size: " + ram_note,
            backup_measurements,
            bars["p0_1_backup"],
        )

    # ---- verify the freshly-written set ------------------------------------- #
    vt0 = time.monotonic()
    verr: str | None = None
    vrep: dict | None = None
    try:
        vrep = verify_stream_backup(dest_dir, passphrase)
    except Exception as exc:  # noqa: BLE001
        verr = _exception_text(exc, passphrase)
    # The engine's own failure lines come back as DATA (``problems``), in no handler of this module, and one of
    # them (a decrypt failure) carries the exception's own words: the engine scrubs it where it makes it, and
    # this is the net where the lines are copied, line by line, never the verdicts and the success sentence
    # around them (the coordinator's delta check of #1312, F2; its check of #1318, B1).
    raw_problems = None if vrep is None else vrep.get("problems")
    problems = scrubbed_value(raw_problems, passphrase)
    # A passphrase that holds "; " can END one line and START the next (the join below is "; " only), and no line holds either
    # half whole. The lines read as one text are the check the line-by-line pass cannot make, and it is made on the RAW lines:
    # once an item has been scrubbed of another secret ("half" out of "left half"), the join of the scrubbed items no longer
    # holds the key either. When the clean text differs from the join of the scrubbed items, the measurement is the clean text
    # alone, so no half of the key stays in any item of the list.
    clean_joined = scrubbed(_joined_problems(raw_problems), passphrase)
    if isinstance(problems, list) and problems and clean_joined != _joined_problems(problems):
        problems = [clean_joined]
    verify_measurements = {
        "duration_s": round(time.monotonic() - vt0, 3),
        "ok": None if vrep is None else vrep.get("ok"),
        "signature": None if vrep is None else vrep.get("signature"),
        # R800: whose key signed, compared with this installation's own key
        "signed_by": None if vrep is None else vrep.get("signed_by"),
        "signer_key": None if vrep is None else vrep.get("signer_key"),
        "decrypted": None if vrep is None else vrep.get("decrypted"),
        "bad_volumes": None if vrep is None else vrep.get("bad_volumes"),
        "missing_volumes": None if vrep is None else vrep.get("missing_volumes"),
        "parity": None if vrep is None else vrep.get("parity"),
        "problems": problems,
        "method": None if vrep is None else vrep.get("method"),
    }
    if verr is not None:
        verify_check = _verdict(
            "fail", f"verification raised: {verr}", verify_measurements, bars["p0_1_verify"]
        )
    elif vrep and vrep.get("ok"):
        verify_check = _verdict(
            "pass",
            "the volume manifest matches its signature (content unchanged since it was "
            + "signed; " + _signed_by_words(vrep.get("signed_by"), vrep.get("signer_key")) + ") and "
            + "every volume checksum matches; the "
            + ("passphrase decrypted every volume and " if vrep.get("decrypted") else "")
            + "member checksums cross-checked the signed envelope.",
            verify_measurements,
            bars["p0_1_verify"],
        )
    else:
        # The join puts two lines side by side, so the tail is the join of the RAW lines scrubbed as one text (above); the lead
        # is the check's own words and is left alone.
        probs = clean_joined if raw_problems else "unknown"  # no lines: the check's own word, which no key is a piece of
        verify_check = _verdict(
            "fail", f"verification failed: {probs}", verify_measurements, bars["p0_1_verify"]
        )
    return backup_check, verify_check


# --------------------------------------------------------------------------- #
#  P0.2 — staged restore round-trip + dry-run merge preview (never commits)
# --------------------------------------------------------------------------- #
def _joined_problems(problems: Any) -> str:
    """The engine's failure lines as ONE text, the way the reason prints them (``"unknown"`` when it gave none)."""
    return "; ".join(str(p) for p in problems) if isinstance(problems, list) and problems else "unknown"


def _check_restore(
    ctx: Any, dest_dir: Path, passphrase: str, staging_root: Path
) -> dict:
    """Restore the just-written set into a THROWAWAY staging dir and run a dry-run
    merge PREVIEW (``commit=False``) — the live corpus is only ever read, never
    replaced. Returns the check; the staging is always cleaned up."""
    from src.backup.artifact import cleanup_staging, read_volume_backup
    from src.backup.merge import run_restore

    bars = _acceptance_bars()
    with contextlib.suppress(Exception):
        ctx.set_progress(detail="restore: staging")

    staged = None
    t0 = time.monotonic()
    with _RssSampler() as rss:
        try:
            staged = read_volume_backup(
                dest_dir, passphrase, staging_root=staging_root, include_merge_budget=True
            )
            with contextlib.suppress(Exception):
                ctx.set_progress(detail="restore: dry-run merge preview")
            report = run_restore(staged, commit=False, reindex_imported=False)
        except Exception as exc:  # noqa: BLE001 - a restore fault is a measured FAIL
            with contextlib.suppress(Exception):
                if staged is not None:
                    cleanup_staging(staged)
            return _verdict(
                "fail",
                f"the staged restore probe did not complete: {_exception_text(exc, passphrase)}",
                {"duration_s": round(time.monotonic() - t0, 3), "peak_rss_mb": rss.peak_mb},
                bars["p0_2_restore"],
            )
    duration_s = round(time.monotonic() - t0, 3)

    staged_bytes = 0
    with contextlib.suppress(Exception):
        staged_bytes = sum(
            p.stat().st_size for p in staged.staging_dir.rglob("*") if p.is_file()
        )
    from src.briefing.typed_text import plan_without_typed_text

    committed = bool(report.get("committed"))
    verification_ok = bool((report.get("verification") or {}).get("ok"))
    measurements = {
        "duration_s": duration_s,
        "baseline_rss_mb": rss.baseline_mb,
        "peak_rss_mb": rss.peak_mb,
        "peak_rss_delta_mb": rss.delta_mb,
        "staged_bytes": staged_bytes,
        "signature_state": report.get("signature_state"),
        # R800: "verified" means the content is unchanged since it was signed; whose key signed it
        # (this installation's or another's) is the separate fact, never an origin.
        "signed_by": report.get("signed_by"),
        "artifact_kind": report.get("artifact_kind"),
        "encrypted": report.get("encrypted"),
        "plan": plan_without_typed_text(report.get("plan")),   # row 1234: a watch's name and queries stay out of it
        "verification": report.get("verification"),
        "committed": committed,
    }

    with contextlib.suppress(Exception):
        cleanup_staging(staged)

    if committed:
        # This must be impossible on a preview — surface it as a critical fail
        # rather than a silent pass (never trust a run that claims to have written).
        return _verdict(
            "fail",
            "SAFETY ALARM: the dry-run restore reported committed=true — a preview "
            "must never write the live corpus. Do not trust this run; report it.",
            measurements,
            bars["p0_2_restore"],
        )
    if not verification_ok:
        return _verdict(
            "fail",
            "the restore staged but the dry-run merge verification failed — the "
            "backup may not import cleanly.",
            measurements,
            bars["p0_2_restore"],
        )
    return _verdict(
        "pass",
        "the backup restored into a throwaway staging dir and the dry-run merge "
        "preview verified; the live corpus was only read, never replaced "
        "(committed=false).",
        measurements,
        bars["p0_2_restore"],
    )


# --------------------------------------------------------------------------- #
#  P0.4 — unlock-at-scale (reads the merged per-phase instrumentation)
# --------------------------------------------------------------------------- #
_COLD_BOOT_HOWTO = (
    "To measure unlock on the FULL corpus: cleanly shut the app down (the power "
    "button / Ctrl-C), then start it and unlock. The per-phase timing of that cold "
    "boot is recorded automatically; re-run this validation immediately after to "
    "read it. The recorded timing reflects the corpus size AT that boot, so measure "
    "with the full corpus present. A clean shutdown normally leaves no -wal, so the "
    "boot after it measures steady-state unlock with little or no WAL to replay — "
    "which is the bar. WAL-recovery time is a DIFFERENT measurement, exercised when "
    "a session ends uncleanly; the app records it automatically if that happens, so "
    "there is nothing to stage for it here. Note what an absent -wal does NOT prove: "
    "any connection that opens and closes the store unlinks it, so absence is not "
    "evidence that the previous shutdown was clean — the app's clean-shutdown "
    "sentinel is what answers that."
)


def _wal_sentence(last_unlock: dict) -> str:
    """What the recorded -wal state says this unlock timing actually covered.

    Three states, three different facts — an absent WAL means this timing contains
    no WAL replay, which is NOT the same as a WAL whose size could not be read.
    Saying which one it was is the difference between a number the operator can
    bank against the bar and a number they must re-take.

    What ``absent`` does NOT establish (corrected 2026-09-02, S0.1): that the
    previous shutdown was clean. Any connection that opens and closes the store
    checkpoints and unlinks the -wal, so absence is produced equally by a clean
    close, a wrong-passphrase attempt and an earlier probe. The clean-shutdown
    sentinel answers that question; this field answers only what this timing covered.
    """
    st = last_unlock.get("wal_state_before_open")
    state = (st or {}).get("state")
    if state == "present":
        return (
            f" A -wal of {int((st or {}).get('bytes') or 0):,} bytes was present at open, "
            "so this timing INCLUDES replaying it."
        )
    if state == "absent":
        return (
            " No -wal was present at open, so this timing does NOT include WAL recovery "
            "— it is the steady-state unlock the bar asks for. (It is not evidence that "
            "the previous shutdown was clean: any connection unlinks the -wal.)"
        )
    if state == "unreadable":
        return " The -wal size could not be read, so the WAL component is unmeasured."
    if state == "not-measured":
        return (
            " No -wal reading was taken before the store was opened, so the WAL "
            "component of this timing is unmeasured."
        )
    # Older records (or a forensics failure) carry no state at all — say so rather
    # than let the absence read as either a clean boot or a fault.
    return (
        " This record carries no -wal state, so whether WAL recovery was part of it "
        "is unknown; the next boot records it."
    )


def _slowest_init_step(record: Any) -> dict | None:
    """The slowest step of a stored ``init_db`` step record, or None when there is none to read."""
    from src.database.init_steps import slowest_step

    return slowest_step(record)


def _unlock_verdict(last_unlock: dict | None) -> dict:
    """Pure verdict from the last boot's recorded unlock timing (or its absence)."""
    bar = _acceptance_bars()["p0_4_unlock"]
    if not last_unlock or not isinstance(last_unlock, dict):
        return _verdict(
            "not-measurable",
            "no per-phase unlock timing was recorded from the last boot. " + _COLD_BOOT_HOWTO,
            {"bar_ms": _UNLOCK_BAR_MS, "how_to_time_next_cold_boot": _COLD_BOOT_HOWTO},
            bar,
        )
    phases = last_unlock.get("phases") or []
    total_ms = last_unlock.get("synchronous_total_ms")
    derived = False
    if total_ms is None and phases:
        total_ms = round(sum(float(p.get("ms") or 0) for p in phases), 1)
        derived = True
    # A DERIVED total of 0 (phases present but every phase missing its ms) is not a real
    # measurement — never emit a fabricated "0 ms pass". Production always writes
    # synchronous_total_ms, so this only guards a malformed/partial record.
    if derived and total_ms is not None and float(total_ms) <= 0:
        total_ms = None
    slowest = None
    if phases:
        slowest = max(phases, key=lambda p: float(p.get("ms") or 0))
    measurements = {
        "recorded_at": last_unlock.get("at"),
        "synchronous_total_ms": total_ms,
        "phases": phases,
        "slowest_phase": slowest,
        "wal_bytes_before_open": last_unlock.get("wal_bytes_before_open"),
        "wal_state_before_open": last_unlock.get("wal_state_before_open"),
        "bar_ms": _UNLOCK_BAR_MS,
        "method": last_unlock.get("method"),
        "how_to_time_next_cold_boot": _COLD_BOOT_HOWTO,
    }
    # STORE-02: which step of init_db the time went on. Absent on a record from a build before the steps
    # were timed, and then the verdict says nothing about them rather than naming a step it cannot see.
    init_steps = last_unlock.get("init_db_steps")
    slowest_step = _slowest_init_step(init_steps)
    if slowest_step is not None:
        from src.database.init_steps import METHOD

        measurements["init_db_steps"] = init_steps
        measurements["slowest_init_db_step"] = slowest_step
        measurements["init_db_steps_method"] = METHOD
    if total_ms is None:
        return _verdict(
            "not-measurable",
            "an unlock record exists but carries no total timing. " + _COLD_BOOT_HOWTO,
            measurements,
            bar,
        )
    if float(total_ms) < _UNLOCK_BAR_MS:
        return _verdict(
            "pass",
            f"the last boot's synchronous unlock was {total_ms:.0f} ms, under the "
            f"{_UNLOCK_BAR_MS:.0f} ms bar." + _wal_sentence(last_unlock),
            measurements,
            bar,
        )
    detail = f"the last boot's synchronous unlock was {total_ms:.0f} ms, over the {_UNLOCK_BAR_MS:.0f} ms bar."
    if slowest:
        from src.monitoring.forensics import UNLOCK_INIT_DB_PHASE

        detail += f" Slowest phase: {slowest.get('phase')} ({float(slowest.get('ms') or 0):.0f} ms)."
        if slowest.get("phase") == UNLOCK_INIT_DB_PHASE and slowest_step is not None:
            detail += f" Its slowest step: {slowest_step['step']} ({float(slowest_step['ms']):.0f} ms)."
    return _verdict("fail", detail, measurements, bar)


def _check_unlock() -> dict:
    try:
        from src.monitoring.forensics import session_forensics

        return _unlock_verdict(session_forensics().get("last_unlock"))
    except Exception as exc:  # noqa: BLE001
        return _verdict(
            "not-measurable",
            f"could not read the unlock instrumentation: {record_text(exc, typed=True)}. "
            + _COLD_BOOT_HOWTO,
            {"how_to_time_next_cold_boot": _COLD_BOOT_HOWTO},
            _acceptance_bars()["p0_4_unlock"],
        )


# --------------------------------------------------------------------------- #
#  P0.3 — collector RSS over recent passes + memory-guard state
# --------------------------------------------------------------------------- #
_SOAK_HOWTO = (
    "To measure collector memory: go online and let a multi-day collection soak "
    "run, then re-run this validation. Flat RSS across recycled passes is the pass "
    "signal; a climbing curve is the OOM signature to investigate."
)


def _collector_verdict(samples: list[dict], guard_state: dict) -> dict:
    """Pure verdict from the collect-perf samples + memory-guard state."""
    bar = _acceptance_bars()["p0_3_collector"]
    pass_summaries = [s for s in samples if s.get("kind") == "summary"]
    guard_engaged_samples = sum(1 for s in samples if s.get("memory_guard_engaged"))
    base = {
        "samples_read": len(samples),
        "passes_seen": len(pass_summaries),
        "memory_guard": guard_state,
        "guard_engaged_samples": guard_engaged_samples,
        "how_to_soak": _SOAK_HOWTO,
    }
    if not pass_summaries:
        base["note"] = (
            "no completed collection passes in the recent window — the flat-RSS "
            "property needs a live soak."
        )
        return _verdict("not-measurable", "no collector passes to assess. " + _SOAK_HOWTO, base, bar)

    def _pass_max(s: dict) -> float | None:
        rss = s.get("rss_mb") or {}
        v = rss.get("max")
        return float(v) if isinstance(v, (int, float)) else None

    maxes = [(s.get("pass_id"), _pass_max(s)) for s in pass_summaries]
    numeric = [m for _, m in maxes if m is not None]
    base["pass_rss_max_mb"] = [
        {"pass_id": pid, "rss_max_mb": mx} for pid, mx in maxes
    ]
    if len(numeric) < 2:
        base["note"] = (
            "fewer than two passes carry an RSS curve — one pass cannot show a "
            "trend. Needs a longer soak."
        )
        return _verdict("not-measurable", "not enough passes to assess an RSS trend. " + _SOAK_HOWTO, base, bar)

    first, last = numeric[0], numeric[-1]
    peak = max(numeric)
    rise = round(peak - first, 1)
    # A LEAK IS A LEVEL THAT ROSE AND STAYED RISEN, so the verdict is taken from the
    # SUSTAINED level, never from `peak - first`: max() cannot tell one transient
    # excursion from a climb, and the sampler is process-wide (`psutil.Process()` with
    # no argument), so a backup, a restore or an all-diagnostics build running inside
    # the window lands in the collector's own samples. Field case 2026-08-23: 3 of 193
    # passes exceeded the floor -- the largest inside a restore the app's own
    # pre-restore snapshots timestamp -- while first/median/last were 1323/1371/1303 MB.
    # `peak - first` called that "the OOM signature", which is a fabricated FAIL, and a
    # fabricated failure is exactly as dishonest as a fabricated pass.
    window = max(1, len(numeric) // 5)
    opening = round(sum(numeric[:window]) / window, 1)
    trailing = round(sum(numeric[-window:]) / window, 1)
    sustained = round(trailing - opening, 1)
    spikes = [
        {"pass_id": pid, "rss_max_mb": mx}
        for pid, mx in maxes
        if mx is not None and mx - first > _COLLECTOR_CLIMB_ABS_MB
    ]
    guard_engaged = bool((guard_state or {}).get("engaged"))
    base["rss_first_pass_max_mb"] = first
    base["rss_last_pass_max_mb"] = last
    base["rss_peak_across_passes_mb"] = peak
    base["rss_rise_first_to_peak_mb"] = rise
    base["rss_trend_window_passes"] = window
    base["rss_opening_level_mb"] = opening
    base["rss_trailing_level_mb"] = trailing
    base["rss_sustained_rise_mb"] = sustained
    base["rss_spikes_above_floor"] = spikes
    base["climb_threshold_mb"] = _COLLECTOR_CLIMB_ABS_MB
    base["climb_method"] = (
        f"climbing when the SUSTAINED level rises >{_COLLECTOR_CLIMB_ABS_MB:g} MB — the "
        f"mean of the last {window} pass(es) minus the mean of the first {window}. The "
        "single highest pass is reported separately (rss_rise_first_to_peak_mb, "
        "rss_spikes_above_floor) because one excursion is not a leak: RSS is sampled "
        "process-wide, so a backup, restore or diagnostics build inside the window "
        "inflates individual passes without the collector having grown."
    )
    # HONEST WINDOW CAVEAT: collect_perf trims its log to ~5000 lines (~2 h), so this
    # reads only the RETAINED tail — a SLOWER multi-day leak may not appear here. The
    # true multi-day acceptance signal is the app surviving days of collection without
    # an OOM: check the memory guard did not stay engaged and the previous session
    # ended cleanly (session forensics), not just this window.
    base["window_caveat"] = (
        "assesses only the retained collect-perf window (~2 h / the passes below); a "
        "slower multi-day leak may not show here — the multi-day signal is the app "
        "surviving days of collection without an OOM (memory-guard state + a clean "
        "previous-session end)."
    )
    if sustained > _COLLECTOR_CLIMB_ABS_MB:
        return _verdict(
            "fail",
            f"collector RSS rose {sustained:.0f} MB and stayed risen across "
            f"{len(numeric)} passes ({opening:.0f} -> {trailing:.0f} MB, comparing the "
            f"first and last {window} pass(es)) — over the "
            f"{_COLLECTOR_CLIMB_ABS_MB:.0f} MB climb floor, the OOM signature. "
            "Investigate pass recycling / the memory guard, and run a multi-day soak.",
            base,
            bar,
        )
    guard_note = " The memory guard is currently engaged." if guard_engaged else ""
    spike_note = ""
    if spikes:
        spike_note = (
            f" {len(spikes)} of {len(numeric)} pass(es) did spike above the floor "
            f"(highest {peak:.0f} MB) without the sustained level moving — RSS is "
            "sampled process-wide, so check whether a backup, restore or diagnostics "
            "run overlapped those passes before reading them as collector growth."
        )
    return _verdict(
        "pass",
        f"collector RSS rose only {sustained:.0f} MB across {len(numeric)} passes "
        f"({opening:.0f} -> {trailing:.0f} MB, under the "
        f"{_COLLECTOR_CLIMB_ABS_MB:.0f} MB floor) over the retained "
        f"window.{spike_note}{guard_note} Confirm over a multi-day live soak.",
        base,
        bar,
    )


def _check_collector() -> dict:
    try:
        from src.monitoring.collect_perf import recent_samples
        from src.scheduler import memguard

        # Read the FULL retained window (the log self-trims to ~5000 lines / ~2 h), so
        # every pass summary in it is compared — not just the last few minutes.
        return _collector_verdict(recent_samples(5000), memguard.memory_guard.state())
    except Exception as exc:  # noqa: BLE001
        return _verdict(
            "not-measurable",
            f"could not read the collector instrumentation: {record_text(exc, typed=True)}. "
            + _SOAK_HOWTO,
            {"how_to_soak": _SOAK_HOWTO},
            _acceptance_bars()["p0_3_collector"],
        )


# --------------------------------------------------------------------------- #
#  Verdict + report assembly
# --------------------------------------------------------------------------- #
def _signed_by_words(signed_by: object, signer_key: object) -> str:
    """R800: the signer as the app can state it: this installation's key or another's, never an origin."""
    key = str(signer_key or "")[:16]
    if signed_by == "this-installation":
        return f"signed by this installation, key {key}"
    if signed_by == "another-installation":
        return f"signed by another installation, key {key}"
    return f"signed by key {key}" if key else "signer key not recorded"


def _verdict(verdict: str, reason: str, measurements: dict, bar: str) -> dict:
    """One check block. ``verdict`` in {pass, fail, not-measurable-here}."""
    v = "not-measurable-here" if verdict == "not-measurable" else verdict
    return {
        "verdict": v,
        "reason": reason,
        "acceptance_bar": bar,
        "measurements": measurements,
    }


def _summarize(checks: dict[str, dict]) -> dict:
    """A plain conjunction over the checks — NOT a composite score. The maintainer
    reads each check; this only counts the buckets and states the honest gate."""
    passed = sum(1 for c in checks.values() if c["verdict"] == "pass")
    failed = sum(1 for c in checks.values() if c["verdict"] == "fail")
    not_measurable = sum(1 for c in checks.values() if c["verdict"] == "not-measurable-here")
    return {
        "pass": passed,
        "fail": failed,
        "not_measurable_here": not_measurable,
        "no_check_failed": failed == 0,
        "note": (
            "This is a conjunction of the individual checks, NOT a composite "
            "quality score. Read each check. The tag is gated on the data-safety "
            "checks (backup, verify, restore) passing AND unlock/collector being "
            "measured on a cold boot / multi-day soak — a 'not-measurable-here' is "
            "a step still owed on the operator's machine, never a pass."
        ),
    }


def build_p0_report(
    ctx: Any,
    *,
    dest_dir: Path,
    passphrase: str,
    include_newsletters: bool = True,
    measure_incremental: bool = True,
) -> dict:
    """Run every P0 check and assemble the report dict (no file I/O). The
    passphrase is used but never stored in the report."""
    # The restore probe stages under the dest drive (which has the room a full-corpus
    # conversion + working copy needs), so it lives OUTSIDE data_dir's janitor scope.
    # Name it with the swept ``.restore-`` prefix so a crash leftover (which for an
    # ENCRYPTED live corpus contains a PLAINTEXT staged copy — an at-rest concern) is
    # reclaimed by sweep_stale_backup_temps, and proactively sweep any OLD leftover on
    # this drive from a previously-crashed probe before we begin.
    from src.backup.stream_backup import sweep_stale_backup_temps
    from src.utils.export_envelope import app_version

    with contextlib.suppress(Exception):
        sweep_stale_backup_temps(dest_dir)
    staging_root = dest_dir / f".restore-p0-probe-{os.getpid()}"
    checks: dict[str, dict] = {}
    try:
        with contextlib.suppress(Exception):
            ctx.set_progress(total=5, done=0, detail="P0.1 backup")
        backup_check, verify_check = _check_backup(
            ctx,
            dest_dir,
            passphrase,
            include_newsletters=include_newsletters,
            measure_incremental=measure_incremental,
        )
        checks["p0_1_backup"] = backup_check
        checks["p0_1_verify"] = verify_check
        with contextlib.suppress(Exception):
            ctx.set_progress(done=2, detail="P0.2 restore probe")

        # Probe restore whenever the backup COMPLETED (pass OR not-measurable-here — a
        # sub-scale run still wrote a valid set) AND it verified. Only a FAILED or
        # cancelled backup has nothing safe to restore.
        if backup_check["verdict"] != "fail" and verify_check["verdict"] == "pass" and not ctx.stopping:
            staging_root.mkdir(parents=True, exist_ok=True)
            checks["p0_2_restore"] = _check_restore(ctx, dest_dir, passphrase, staging_root)
        else:
            checks["p0_2_restore"] = _verdict(
                "not-measurable",
                "restore was not probed because the backup did not complete and "
                "verify cleanly (or was cancelled).",
                {},
                _acceptance_bars()["p0_2_restore"],
            )

        with contextlib.suppress(Exception):
            ctx.set_progress(done=3, detail="P0.4 unlock")
        checks["p0_4_unlock"] = _check_unlock()
        with contextlib.suppress(Exception):
            ctx.set_progress(done=4, detail="P0.3 collector")
        checks["p0_3_collector"] = _check_collector()
        with contextlib.suppress(Exception):
            ctx.set_progress(done=5, detail="done")
    finally:
        # Never leave the throwaway restore staging behind, on any path.
        import shutil

        shutil.rmtree(staging_root, ignore_errors=True)

    report = {
        "schema": P0_VALIDATION_SCHEMA,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "app_version": app_version(),
        "backup_engine_format": backup_engine_format(),
        "dest_dir": str(dest_dir),
        "cancelled": bool(ctx.stopping),
        "checks": checks,
        "summary": _summarize(checks),
        "method": (
            "Drives the real backup engine against the operator's live corpus, "
            "verifies it, probes a staged restore + dry-run merge PREVIEW (the "
            "restore never writes the live corpus), and reads the merged unlock + collector "
            "instrumentation. Measurements only, no composite score; a check that "
            "cannot run here says why and names the operator step that would."
        ),
    }
    return report


# --------------------------------------------------------------------------- #
#  Persistence (server-side file the download endpoint + debug bundle read)
# --------------------------------------------------------------------------- #
def _write_report_atomic(report: dict) -> Path:
    """Write the report to a dated file via a ``.part`` + atomic rename, keeping
    only the newest so the channel is one-shot (old reports just consume disk)."""
    out_dir = _report_dir()
    fname = f"oo-p0-validation-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    final = out_dir / fname
    part = out_dir / (fname + ".part")
    part.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(part, final)
    for old in (*out_dir.glob("oo-p0-validation-*.json"), *out_dir.glob("oo-p0-validation-*.json.part")):
        if old != final:
            with contextlib.suppress(OSError):
                old.unlink()
    return final


def last_p0_validation_report() -> dict:
    """The newest saved report (for the debug bundle / all-diagnostics), or an
    honest stub when none has been run — never fabricates a result."""
    from src.briefing.typed_text import plan_without_typed_text

    try:
        out_dir = _report_dir()
        files = sorted(out_dir.glob("oo-p0-validation-*.json"))
        if not files:
            return {
                "schema": P0_VALIDATION_SCHEMA,
                "available": False,
                "note": (
                    "no P0 validation has been run yet — run it from Settings -> "
                    "Diagnostics, or POST /api/diagnostics/p0-validation."
                ),
            }
        report = json.loads(files[-1].read_text(encoding="utf-8"))
        # A report saved before row 1234 holds the plan's differences in full, a watch's name and queries among them.
        held = ((report.get("checks") or {}).get("p0_2_restore") or {}).get("measurements")
        if isinstance(held, dict) and "plan" in held:
            held["plan"] = plan_without_typed_text(held["plan"])
        report["available"] = True
        report["source_file"] = files[-1].name
        return report
    except Exception as exc:  # noqa: BLE001
        return {"schema": P0_VALIDATION_SCHEMA, "available": False, "error": record_text(exc, typed=False, limit=300)}


# --------------------------------------------------------------------------- #
#  The job worker (BackgroundJob) + a readable renderer
# --------------------------------------------------------------------------- #
def run_p0_validation(
    ctx: Any,
    *,
    dest_dir: str,
    passphrase: str,
    include_newsletters: bool = True,
    measure_incremental: bool = True,
) -> dict:
    """BackgroundJob worker: validate inputs, run every check, persist the report,
    and return the file location + the full report (the passphrase never lands in
    the returned dict)."""
    if not passphrase:
        raise ValueError("a backup passphrase is required to run the P0 validation")
    dest = validate_dest_dir(dest_dir)
    report: dict | None = None
    try:
        report = build_p0_report(
            ctx,
            dest_dir=dest,
            passphrase=passphrase,
            include_newsletters=include_newsletters,
            measure_incremental=measure_incremental,
        )
    finally:
        # A backup that did NOT complete cleanly (a cancel, a real error, or a crash
        # mid-report) must never leave a partial set that looks complete. Clean it —
        # cleanup_cancelled_build preserves a PREVIOUS complete backup at this dest and
        # removes only unreferenced partials, so it is safe on a fresh dest AND on a
        # refresh. A PASSED backup is a valid backup left for the operator to keep.
        backup_passed = bool(
            report and report.get("checks", {}).get("p0_1_backup", {}).get("verdict") == "pass"
        )
        if not backup_passed:
            with contextlib.suppress(Exception):
                from src.backup.stream_backup import cleanup_cancelled_build

                cleanup_cancelled_build(dest)
    path = _write_report_atomic(report)
    return {"path": str(path), "filename": path.name, "report": report}


def render_p0_validation_text(report: dict) -> str:
    """A plain-text rendering of the report for the operator (the readable half of
    the JSON+readable artifact)."""
    lines: list[str] = []
    lines.append("Open Omniscience — P0 data-safety validation report")
    lines.append("=" * 54)
    lines.append(f"created:            {report.get('created_at')}")
    lines.append(f"app version:        {report.get('app_version')}")
    lines.append(f"backup engine:      {report.get('backup_engine_format')}")
    lines.append(f"destination:        {report.get('dest_dir')}")
    if report.get("cancelled"):
        lines.append("STATUS:             CANCELLED (partial)")
    s = report.get("summary") or {}
    lines.append(
        f"summary:            {s.get('pass', 0)} pass · {s.get('fail', 0)} fail · "
        f"{s.get('not_measurable_here', 0)} not-measurable-here"
    )
    lines.append("")
    order = [
        ("p0_1_backup", "P0.1 backup (streaming, bounded RAM)"),
        ("p0_1_verify", "P0.1 verify (manifest matches its signature + volume checksums)"),
        ("p0_2_restore", "P0.2 restore (staged probe + dry-run merge preview)"),
        ("p0_4_unlock", "P0.4 unlock (< 2 s bar)"),
        ("p0_3_collector", "P0.3 collector (flat RSS across passes)"),
    ]
    checks = report.get("checks") or {}
    for key, title in order:
        c = checks.get(key)
        if not c:
            continue
        lines.append(f"[{c.get('verdict', '?').upper()}] {title}")
        lines.append(f"    {c.get('reason', '')}")
        lines.append("")
    lines.append(s.get("note", ""))
    return "\n".join(lines)
