"""How far an import is, in steps, and what can honestly be said about the time (row 1663).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE STEPS. The run used to count whole backups, so one big backup stood at 0 % for days (field report 2026-12-27). A corpus
backup now counts its own steps: the phases of its restore, with the merge phase counted as its table steps. A queue item
of another kind counts one, and the search-index merge after the last item one more. A step is not a share of the data or of
the time, and the screen says so. A held backup (checkpoint K > 1) walks a shorter plan, which fills the same share. The
count only goes up while a run runs: each item keeps the highest step it reached, and the queue the highest count it showed,
because a checkpoint group that is thrown away takes finished backups back. It reaches the total only at a run's real end.

THE TIME. Three things, and never a number nobody measured:
  * the step under way: how far its table is and the time left at the speed of its last batches. That measurement has one
    home, ``src.monitoring.live_stats`` (R1256), which the task manager shows too; nothing here measures it again;
  * the whole backup: NOT given, with the reason. Tried on the three finished imports one computer had recorded: a forecast
    of the later steps from an earlier import, scaled by how long the backup's file took to write (two of the sizes were
    not known) and by the pace so far, held the true time in 4 of 54 cases and was often several times too short or long;
  * for comparison, a fact: how long the steps after this one took in an earlier finished import on this computer (of the
    last eight, the nearest in size), with its date and its size, read from the run journals (``src.backup.runlog``) once
    per backup. A held backup ends before the library is swapped, so it is only compared with held ones, and a full one
    with full ones.
"""

from __future__ import annotations

import json
import math
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

#: How many finished imports' journals are read, newest first, whether or not they can be compared. Line by line, once.
_PAST_RUNS = 8

#: Twice what the app lets a journal's milestones grow to (``runlog._MILESTONE_CAP_BYTES``): a larger file is not one of its own.
_MAX_JOURNAL_BYTES = 128 * 1024 * 1024


def plan_units(phase_total: int | None = None) -> list[str]:
    """The steps of one corpus backup, named as the run journal names them ("" for the two phases before the restore).

    ``phase_total`` tells which of the restore's plans is running (a held backup's is shorter); without it, the plan of a
    backup that is written to the library on its own."""
    from src.backup.merge import _merge_steps, restore_stage_plan
    from src.backup.volume_job import _RESTORE_MANAGER_PHASES, defer_reindex

    before = [""] * len(_RESTORE_MANAGER_PHASES)
    plans = [
        restore_stage_plan(commit=True, reindex_imported=reindex, hold_after_merge=held)
        for reindex, held in ((not defer_reindex(), False), (True, False), (False, False), (False, True))
    ]
    plan = next((p for p in plans if len(p) + len(before) == phase_total), plans[0])
    out = list(before)
    for stage in plan:
        if stage == "merge":  # its table steps, then the search index, which ``merge_corpus`` counts as one more
            out += [f"merge_step:{name}" for name in (*(name for name, _fn in _merge_steps()), "search index")]
        else:
            out.append(stage)
    return out


def position(progress: dict[str, Any]) -> tuple[int, list[str]] | None:
    """``(steps finished, the steps)`` of the corpus backup whose live progress this is; None when it does not say where it is."""
    index, total = progress.get("phase_index"), progress.get("phase_total")
    if not isinstance(index, int) or not isinstance(total, int) or not 0 < index <= total:
        return None
    units = plan_units(total)
    merge = [i for i, name in enumerate(units) if name.startswith("merge_step:")]
    first, count = merge[0], len(merge)
    done = index - 1
    if done == first:
        step = progress.get("merge_step")
        done += min(count, max(0, step)) if isinstance(step, int) else 0
    elif done > first:
        done += count - 1
    return min(done, len(units)), units


def is_held(progress: dict[str, Any]) -> bool:
    """Whether the backup under way ends before the swap (it waits for its checkpoint)."""
    at = position(progress)
    return at is not None and "swap" not in at[1]


def note(item: dict[str, Any], progress: dict[str, Any]) -> None:
    """Record on the queue item how far it got: a share of its own steps, and never lower than before."""
    at = position(progress)
    if at is not None:
        item["steps_reached"] = max(_reached(item), at[0] / len(at[1]))


def _reached(item: dict[str, Any]) -> float:
    """The item's recorded share, 0 where the queue file holds something else than a share."""
    v = item.get("steps_reached")
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1 else 0.0


def run_steps(items: list[dict[str, Any]], tuning_done: bool) -> tuple[int, int]:
    """``(done, total)`` steps of the whole run. The total depends only on what the run holds, so it never moves."""
    done = total = 0
    each = len(plan_units()) if any(it.get("kind") == "corpus" for it in items) else 1
    for it in items:
        weight = each if it.get("kind") == "corpus" else 1
        total += weight
        if it.get("state") in ("done", "skipped", "staged"):
            done += weight
        elif it.get("kind") == "corpus":
            # The small addition keeps 17/45 * 45 at 17. A backup that has not ended keeps its last step open.
            done += min(weight - 1, int(weight * _reached(it) + 1e-6))
    return done + (1 if tuning_done else 0), total + 1


def _read_past(path: Path) -> dict[str, Any] | None:
    """One finished import: its size, its start, and how many seconds were left of it when each step ended."""
    size = started = end = None
    ended_at: dict[str, float] = {}
    with open(path, "rb") as fh:
        for line in fh:
            # The lines that are not needed (ticks, statements) are most of a journal: they are not parsed.
            if not any(w in line for w in (b'"stage_end"', b'"import_scale"', b'"run_begin"', b'"run_end"', b'"discarded"')):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            ev, el = rec.get("ev"), rec.get("el_s")
            if not isinstance(el, (int, float)) or not 0 <= el < 1e9:  # NaN is neither; the longest run is far below
                el = None
            if ev == "run_begin":
                started = rec.get("t")
            elif ev == "import_scale":
                size = rec.get("staged_bytes")
            elif ev == "stage_end" and isinstance(rec.get("name"), str) and el is not None:
                ended_at[rec["name"]] = float(el)
            elif ev == "run_end":
                end = el if rec.get("outcome") == "ok" else None
    if not isinstance(size, int) or not 0 < size < 1 << 60 or not isinstance(started, str) or end is None:
        return None
    datetime.strptime(started, "%Y-%m-%dT%H:%M:%S%z")  # as the journal writes it, or this journal is skipped
    # Swapped in, or held for its checkpoint with its report written. A merge refused at its check also ends "ok", with neither.
    if not any(n.startswith("merge_step:") for n in ended_at) or not {"swap", "report_json_write"} & set(ended_at):
        return None
    return {"started_at": started, "bytes": size, "held": "swap" not in ended_at, "after": {n: max(0.0, float(end) - el) for n, el in ended_at.items()}}


def nearest_past_import(staged_bytes: int | None, *, held: bool = False) -> dict[str, Any] | None:
    """Of the last finished imports on this computer, the one whose size is nearest to ``staged_bytes``, or None. Never raises.

    ``held``: this backup waits for its checkpoint, so its steps end before the swap; only the same kind is compared."""
    if not isinstance(staged_bytes, int) or staged_bytes <= 0:
        return None
    try:
        from src.backup import runlog

        found: list[dict[str, Any]] = []
        read = 0
        for path in sorted(runlog.run_logs_dir().glob("imp-*.jsonl"), key=lambda p: p.name, reverse=True):
            if path.name.endswith(".beat.jsonl"):
                continue
            try:
                st = path.stat()
                # Never a named pipe (opening one waits for ever), nor a file larger than a journal can grow.
                if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_JOURNAL_BYTES or not runlog.ended_ok(path):
                    continue
                read += 1
                past = _read_past(path)
            except Exception:  # noqa: BLE001 - one damaged journal must not hide the others
                past = None
            if past is not None and past["held"] == held:
                found.append(past)
            if read >= _PAST_RUNS:
                break
        return min(found, key=lambda p: abs(math.log(p["bytes"] / staged_bytes)), default=None)
    except Exception:  # noqa: BLE001 - a comparison must never cost the import it is shown beside
        return None


def time_left(progress: dict[str, Any], past: dict[str, Any] | None, staged_bytes: int | None) -> dict[str, Any]:
    """What is known about the time: the step under way, and the comparison. The whole backup has no figure (module text)."""
    from src.monitoring import live_stats

    at = position(progress)
    out: dict[str, Any] = {"step": live_stats.step_now() if progress.get("phase") == "merging" else None, "past": None}
    if at is not None and past is not None and at[0] < len(at[1]):
        seconds = past["after"].get(at[1][at[0]])
        if seconds is not None:
            out["past"] = {"started_at": past["started_at"], "bytes": past["bytes"], "seconds": round(seconds, 1),
                           "this_bytes": staged_bytes}
    return out
