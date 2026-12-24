"""Keeping one UCDP release per dataset in the library, and reading it back (row 1149, S08-01 S1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE SWAP IS ATOMIC FOR EVERY READER (the coordinator's 2026-12-18 ruling on row 1149, condition 4). A release is written in
batches under ITS OWN version while the version :class:`~src.database.models.ConflictDataset` names stays the one every reader
uses; only once the whole file is read does that row flip, in one commit, and only then do the old rows go. So a fetch that
fails, a file that turns out bad halfway, a Stop or a crash leaves the release held before exactly as it was: the rows written
so far are of a version no reader looks at, and :func:`load_release` removes them first thing the next time. A file with no
readable event never replaces anything.

GED AND CANDIDATE STAY APART. They are two datasets with a row each in ``conflict_datasets``: a Candidate release never
replaces a GED one or the other way round, and every reader says which it read, Candidate as PRELIMINARY.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import and_, case, delete, exists, func, insert, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.conflict.files import ReleaseRefused
from src.conflict.gw import FORMER_STATES, PREDECESSOR_UNTIL, iso2_for
from src.conflict.ucdp import CAVEAT, DATASETS, METHOD, ConflictEvent, ParseTally
from src.database.models import ConflictDataset
from src.database.models import ConflictEvent as EventRow

#: Rows written per commit. A batch is the most a Stop or a failure can leave of a release not yet live.
BATCH = 2000
#: Old or abandoned rows removed per commit, so no single write holds the library for long.
DELETE_BATCH = 5000
#: The most events one release may hold here: GED 26.1 holds 417,968; a file past this is not a release.
MAX_EVENTS = 3_000_000

LICENCE = "CC BY 4.0"
LICENCE_URL = "https://creativecommons.org/licenses/by/4.0/"
#: UCDP's own words for its two datasets, as its attribution names them.
DATASET_NAMES = {"ged": "UCDP Georeferenced Event Dataset (GED) Global", "candidate": "UCDP Candidate Events Dataset"}


class EmptyRelease(ValueError):
    """The file held no event this app could read: it replaces nothing."""


def attribution(dataset: str, version: str) -> str:
    """UCDP's licence line for one release, kept with its rows and carried by every export that carries them."""
    return f"Source: {DATASET_NAMES[dataset]} version {version}, Uppsala Conflict Data Program (ucdp.uu.se), {LICENCE}."


def _row(ev: ConflictEvent) -> dict:
    code = ev.violence_code
    return {
        "dataset": ev.dataset, "version": ev.version, "event_id": ev.event_id,
        "violence_type": int(code) if ev.violence_kind is not None and code is not None else None,
        "conflict_id": ev.conflict_id, "conflict_name": _cut(ev.conflict_name, 300), "dyad_name": _cut(ev.dyad_name, 300),
        "side_a": _cut(ev.side_a, 300), "side_b": _cut(ev.side_b, 300), "country": _cut(ev.country, 120),
        "country_gw": ev.country_gw, "iso2": iso2_for(ev.country_gw, ev.date_start), "region": _cut(ev.region, 60),
        "adm_1": _cut(ev.adm_1, 200), "adm_2": _cut(ev.adm_2, 200), "where_description": _cut(ev.where_description, 500),
        "where_prec": ev.where_prec, "event_clarity": ev.event_clarity, "date_start": ev.date_start, "date_end": ev.date_end,
        "date_prec": ev.date_prec, "latitude": ev.latitude, "longitude": ev.longitude,
        "deaths_low": ev.fatalities.low, "deaths_best": ev.fatalities.best, "deaths_high": ev.fatalities.high,
        "deaths_a": ev.deaths_by_side.get("a"), "deaths_b": ev.deaths_by_side.get("b"),
        "deaths_civilians": ev.deaths_by_side.get("civilians"), "deaths_unknown": ev.deaths_by_side.get("unknown"),
        "number_of_sources": ev.number_of_sources, "source_original": _cut(ev.source_original, 500),
    }


def _former_state():
    """An event in a state that no longer exists: a former state's number, or a number dated before it became today's state."""
    return or_(EventRow.country_gw.in_(FORMER_STATES), *[
        and_(EventRow.country_gw == gw, or_(EventRow.date_start.is_(None), EventRow.date_start < until))
        for gw, until in sorted(PREDECESSOR_UNTIL.items())])


def _cut(text: str | None, limit: int) -> str | None:
    """The text as stored: NUL removed (a database text value is cut at it by some readers) and cut to ``limit``."""
    return text.replace("\x00", "")[:limit] if text is not None else None


def current_version(session: Session, dataset: str) -> str | None:
    row = session.get(ConflictDataset, dataset)
    return row.version if row is not None else None


def _drop_rows(session_factory: Callable[[], Session], dataset: str, keep: str | None, only: str | None = None, *,
               guard: bool = True) -> int:
    """Remove a dataset's rows of every version but ``keep`` (or of ``only``), in batches, each its own commit.

    With ``guard`` (the default) the rows of the version the dataset's pointer names NOW are never removed, the guard riding in
    the statements themselves: whatever moved the pointer meanwhile (a restore), a held release keeps its rows."""
    removed = 0
    held = exists().where(ConflictDataset.dataset == EventRow.dataset, ConflictDataset.version == EventRow.version)
    while True:
        with session_factory() as s:
            q = select(EventRow.id).where(EventRow.dataset == dataset)
            if only is not None:
                q = q.where(EventRow.version == only)
            elif keep is not None:
                q = q.where(EventRow.version != keep)
            if guard:
                q = q.where(~held)
            ids = [r[0] for r in s.execute(q.limit(DELETE_BATCH))]
            if not ids:
                return removed
            stmt = delete(EventRow).where(EventRow.id.in_(ids))
            gone = cast(CursorResult, s.execute(stmt.where(~held) if guard else stmt))
            s.commit()
            if not gone.rowcount or gone.rowcount < 0:  # nothing removed (all guarded), or a count the driver did not give
                return removed
            removed += int(gone.rowcount)


def version_key(version: str) -> tuple[int, ...]:
    """A UCDP version as numbers, so 26.0.10 sorts after 26.0.9 and 26.1 after every 26.0.x."""
    return tuple(int(p) for p in version.split("."))


def load_release(
    session_factory: Callable[[], Session],
    events: Iterable[ConflictEvent],
    *,
    dataset: str,
    version: str,
    origin: str,
    tally: ParseTally,
    stopping: Callable[[], bool] = lambda: False,
    progress: Callable[[int], None] = lambda n: None,
    check_held: bool = False,
    expect_held: tuple[str, int] | None = None,
) -> dict:
    """Write one parsed release and make it the dataset's live one, atomically for every reader. Returns what happened.

    ``session_factory`` gives a fresh session (the caller's ``SessionLocal``); each batch is its own commit so the library is
    never held for the whole file. ``events`` must be ``dataset``/``version``'s (the parser stamps them). A release already
    live is not loaded again (``already_held``). On ANY exception or a Stop, the rows this call wrote are removed and the
    release held before stays live; the exception propagates (a Stop raises :class:`InterruptedError`).

    With ``check_held`` (row 1152, R1098) the release the person's confirm named as held (``expect_held``: version and event
    count, or None for none) must still be the one held, before any row is written and again at the flip; otherwise nothing is
    replaced and the answer is ``held_changed`` with what is held now."""
    if dataset not in DATASETS or origin not in ("fetch", "file"):
        raise ValueError("unknown dataset or origin")
    if check_held:
        # Before anything is touched, leftovers included: a confirm that named another release changes nothing.
        with session_factory() as s:
            now = _held_ref(s, dataset)
        if now != expect_held:
            return _held_changed(dataset, version, now, 0)
    with session_factory() as s:
        live = current_version(s, dataset)
    # Leftovers of a load that never finished (a crash): no reader ever saw them.
    leftovers = _drop_rows(session_factory, dataset, keep=live) if live is not None else _drop_rows(session_factory, dataset, None)
    if live is not None and version_key(version) < version_key(live):
        # A release older than the one held never replaces it (the ruling: a NEWER release replaces the held one).
        return {"state": "older_than_held", "dataset": dataset, "version": version, "held_version": live,
                "leftovers_removed": leftovers}
    if live == version:
        with session_factory() as s:
            held_rows = int(s.execute(select(func.count()).select_from(EventRow).where(_live(dataset, version))).scalar() or 0)
        if held_rows:
            return {"state": "already_held", "dataset": dataset, "version": version, "leftovers_removed": leftovers}
        # A pointer with no rows behind it (a forged or damaged restore) holds nothing: the release is loaded again.
    written = 0
    held_now: tuple[str, int] | None = None
    # A failed load removes the rows it wrote; those of the release the pointer names are guarded, except when the pointer already
    # named this very version as the load began (an empty pointer loaded again), whose rows are this load's own.
    cleanup_guard = live != version
    try:
        batch: list[dict] = []
        for ev in events:
            if ev.dataset != dataset or ev.version != version:
                raise ValueError("an event of another release reached this load")
            batch.append(_row(ev))
            if written + len(batch) > MAX_EVENTS:
                raise ReleaseRefused(f"the file holds more than {MAX_EVENTS} events, far more than a UCDP release", "too_large")
            if len(batch) >= BATCH:
                if stopping():
                    raise InterruptedError("stopped")
                written += _write(session_factory, batch)
                batch = []
                progress(written)
        if batch:
            written += _write(session_factory, batch)
            progress(written)
        if stopping():
            raise InterruptedError("stopped")
        if written == 0:
            raise EmptyRelease("the file held no event that could be read; the release held before is kept")
        # The flip is a compare-and-swap: the pointer is written only where it still names what was read here (and, with
        # ``check_held``, what the person's confirm named), in ONE statement, so nothing that moved it in between is overwritten.
        with session_factory() as s:
            before = _held_ref(s, dataset)
            if check_held and before != expect_held:
                held_now = before
                raise _HeldChanged()
            # A reload of the version the pointer already named (it had no rows) replaced nothing.
            replaced = before if before is not None and before[0] != version else (None, None)
            values = {"version": version, "origin": origin, "loaded_at": datetime.now(UTC), "events": written,
                      "tally_json": json.dumps(tally.as_dict(), sort_keys=True), "replaced_version": replaced[0],
                      "replaced_events": replaced[1], "attribution": attribution(dataset, version)}
            if before is None:
                try:
                    s.execute(insert(ConflictDataset).values(dataset=dataset, **values))
                    s.commit()
                except IntegrityError:
                    s.rollback()
                    held_now = _held_ref(s, dataset)
                    raise _HeldChanged() from None
            else:
                done = cast(CursorResult, s.execute(update(ConflictDataset).where(
                    (ConflictDataset.dataset == dataset) & (ConflictDataset.version == before[0])
                    & (ConflictDataset.events == before[1])).values(**values)))
                if done.rowcount != 1:
                    s.rollback()
                    held_now = _held_ref(s, dataset)
                    raise _HeldChanged()
                s.commit()
    except _HeldChanged:
        # Always guarded: a pointer that moved names a release this load did not make live, whatever its version. (Moved to this
        # very version with another count, it would keep this load's rows: unreachable while the one conflict job runs alone
        # and a restore neither runs beside it nor starts during it.)
        with contextlib.suppress(Exception):
            _drop_rows(session_factory, dataset, None, only=version)
        return _held_changed(dataset, version, held_now, leftovers)
    except BaseException:
        # The load's own error is the one reported: a cleanup that fails too (the store locked, the disk full) is left for
        # the next load's leftover sweep rather than raised over it.
        with contextlib.suppress(Exception):
            _drop_rows(session_factory, dataset, None, only=version, guard=cleanup_guard)
        raise
    removed = _drop_rows(session_factory, dataset, keep=version)
    return {
        "state": "loaded", "dataset": dataset, "version": version, "events": written, "replaced_version": replaced[0],
        "replaced_events": replaced[1], "old_rows_removed": removed, "leftovers_removed": leftovers, "tally": tally.as_dict(),
    }


class _HeldChanged(Exception):  # noqa: N818 - internal control flow of load_release, never raised past it
    """The release held changed since the person's confirm: the load replaces nothing."""


def _held_ref(s: Session, dataset: str) -> tuple[str, int] | None:
    row = s.get(ConflictDataset, dataset)
    return (row.version, row.events) if row is not None else None


def _held_changed(dataset: str, version: str, now: tuple[str, int] | None, leftovers: int) -> dict:
    return {"state": "held_changed", "dataset": dataset, "version": version, "held_version": now[0] if now else None,
            "held_events": now[1] if now else None, "leftovers_removed": leftovers}


def remove_release(session_factory: Callable[[], Session], dataset: str, *, version: str | None, events: int | None,
                   stopping: Callable[[], bool] = lambda: False) -> dict:
    """Remove the dataset's held release, on the person's explicit request (row 1152, R1098). Returns what happened.

    The person confirmed a release by its version and event count; the pointer is removed only where it still names exactly
    that, in one guarded DELETE (``moved`` when it does not: a load or a restore changed it meanwhile). The pointer goes first,
    in one commit, so every reader stops seeing the release at once; its rows follow in batches (``_sweep_unheld``). With
    ``version`` None no release is removed: rows a stopped or failed removal left, which no pointer names, are cleared
    (``cleared``; ``moved`` if a release is held again). Nothing else is removed, and nothing calls this but the person's request."""
    if dataset not in DATASETS:
        raise ValueError("unknown dataset")
    with session_factory() as s:
        if version is None:
            gone = s.get(ConflictDataset, dataset) is None
        else:
            done = cast(CursorResult, s.execute(delete(ConflictDataset).where(
                (ConflictDataset.dataset == dataset) & (ConflictDataset.version == version)
                & (ConflictDataset.events == events))))
            gone = done.rowcount == 1
            s.commit()
        if not gone:
            row = s.get(ConflictDataset, dataset)
            return {"state": "moved", "dataset": dataset, "version": version,
                    "held_version": row.version if row is not None else None,
                    "held_events": row.events if row is not None else None}
    # From here the pointer is gone: nothing below raises, so a removal is never reported as one that removed nothing.
    removed, failed = _sweep_unheld(session_factory, dataset, stopping)
    left: int | None = None
    back: tuple[str, int] | None = None
    unread = count_unread = False
    try:
        with session_factory() as s:
            back = _held_ref(s, dataset)
    except Exception:  # noqa: BLE001 - what follows is a report; the removal already happened
        unread = True
    if not unread:
        try:
            left = unheld_rows(session_factory, dataset)
        except Exception:  # noqa: BLE001 - the count stays unknown (None), said as such (rows_left_unread)
            left = None
            count_unread = True
    out: dict = {"state": "removed" if version is not None else "cleared", "dataset": dataset, "version": version,
                 "events": events, "rows_removed": removed, "rows_left": left}
    if back is not None:
        # A restore made a release the held one meanwhile: one is held again, so the removal did not stand.
        out.update(state="held_again", held_version=back[0], held_events=back[1])
    if failed:
        out["sweep_failed"] = True
    if count_unread:
        out["rows_left_unread"] = True
    if unread:
        out["state_unread"] = True  # what is held now could not be read back: said so, never assumed
    return out


def _sweep_unheld(session_factory: Callable[[], Session], dataset: str, stopping: Callable[[], bool]) -> tuple[int, bool]:
    """Delete, in batches, the dataset's rows while no pointer names a release of it. Each batch looks at the pointer again in
    the session that deletes, so a release a restore or a load put back meanwhile keeps its rows. A failure stops the sweep and
    is reported (the release stays removed: its pointer is gone), never raised past the removal it follows."""
    removed = 0
    try:
        while not stopping():
            with session_factory() as s:
                if s.get(ConflictDataset, dataset) is not None:
                    break
                ids = [r[0] for r in s.execute(select(EventRow.id).where(EventRow.dataset == dataset).limit(DELETE_BATCH))]
                if not ids:
                    break
                # The guard rides in the DELETE itself, so a pointer written between the look and the delete still wins.
                gone = cast(CursorResult, s.execute(
                    delete(EventRow).where(EventRow.id.in_(ids), ~exists().where(ConflictDataset.dataset == dataset))))
                s.commit()
                if gone.rowcount is None or gone.rowcount <= 0:  # all guarded, or a count the driver did not give
                    break
                removed += int(gone.rowcount)
    except Exception:  # noqa: BLE001 - the store locked, busy or swapped: reported, never raised past the removal
        return removed, True
    return removed, False


def unheld_rows(session_factory: Callable[[], Session], dataset: str) -> int:
    """Rows of the dataset that no pointer names, when none is held (what a stopped or failed removal left). 0 while held:
    a held release's other-version rows are a load's own leftovers, which its next load sweeps."""
    with session_factory() as s:
        return _unheld(s, dataset)


def _unheld(s: Session, dataset: str) -> int:
    if s.get(ConflictDataset, dataset) is not None:
        return 0
    return int(s.execute(select(func.count()).select_from(EventRow).where(EventRow.dataset == dataset)).scalar() or 0)


def _write(session_factory: Callable[[], Session], rows: list[dict]) -> int:
    with session_factory() as s:
        s.execute(insert(EventRow), rows)
        s.commit()
    return len(rows)


def _live(dataset: str, version: str):
    return (EventRow.dataset == dataset) & (EventRow.version == version)


def status(session: Session) -> dict:
    """What the library holds, per dataset, with method, caveat and licence. Local only."""
    out = {}
    for ds in DATASETS:
        row = session.get(ConflictDataset, ds)
        if row is None:
            out[ds] = {"held": False, "status": DATASETS[ds], "unheld_rows": _unheld(session, ds)}
            continue
        live = _live(ds, row.version)
        no_coords, no_country, former, first, last, countries = session.execute(
            select(
                func.sum(case((EventRow.latitude.is_(None), 1), else_=0)),
                func.sum(case((EventRow.iso2.is_(None), 1), else_=0)),
                func.sum(case((_former_state(), 1), else_=0)),
                func.min(EventRow.date_start), func.max(EventRow.date_start), func.count(func.distinct(EventRow.iso2)),
            ).where(live)
        ).one()
        try:
            tally = json.loads(row.tally_json or "{}")
        except ValueError:
            tally = {}
        out[ds] = {
            "held": True, "status": DATASETS[ds], "version": row.version, "origin": row.origin,
            "loaded_at": row.loaded_at.isoformat() if row.loaded_at else None, "events": row.events,
            "first_date": first, "last_date": last, "countries": countries or 0, "no_coordinates": int(no_coords or 0),
            "no_country": int(no_country or 0), "former_state": int(former or 0), "tally": tally,
            "replaced_version": row.replaced_version, "replaced_events": row.replaced_events, "attribution": row.attribution,
        }
    return {"datasets": out, "method": METHOD, "caveat": CAVEAT, "licence": LICENCE, "licence_url": LICENCE_URL}

