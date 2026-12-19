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

from sqlalchemy import and_, case, delete, func, insert, or_, select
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


def _drop_rows(session_factory: Callable[[], Session], dataset: str, keep: str | None, only: str | None = None) -> int:
    """Remove a dataset's rows of every version but ``keep`` (or of ``only``), in batches, each its own commit."""
    removed = 0
    while True:
        with session_factory() as s:
            q = select(EventRow.id).where(EventRow.dataset == dataset)
            if only is not None:
                q = q.where(EventRow.version == only)
            elif keep is not None:
                q = q.where(EventRow.version != keep)
            ids = [r[0] for r in s.execute(q.limit(DELETE_BATCH))]
            if not ids:
                return removed
            s.execute(delete(EventRow).where(EventRow.id.in_(ids)))
            s.commit()
            removed += len(ids)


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
) -> dict:
    """Write one parsed release and make it the dataset's live one, atomically for every reader. Returns what happened.

    ``session_factory`` gives a fresh session (the caller's ``SessionLocal``); each batch is its own commit so the library is
    never held for the whole file. ``events`` must be ``dataset``/``version``'s (the parser stamps them). A release already
    live is not loaded again (``already_held``). On ANY exception or a Stop, the rows this call wrote are removed and the
    release held before stays live; the exception propagates (a Stop raises :class:`InterruptedError`)."""
    if dataset not in DATASETS or origin not in ("fetch", "file"):
        raise ValueError("unknown dataset or origin")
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
        with session_factory() as s:
            row = s.get(ConflictDataset, dataset)
            # A reload of the version the pointer already named (it had no rows) replaced nothing.
            replaced = (row.version, row.events) if row is not None and row.version != version else (None, None)
            if row is None:
                row = ConflictDataset(dataset=dataset)
                s.add(row)
            row.version, row.origin, row.loaded_at, row.events = version, origin, datetime.now(UTC), written
            row.tally_json = json.dumps(tally.as_dict(), sort_keys=True)
            row.replaced_version, row.replaced_events = replaced
            row.attribution = attribution(dataset, version)
            s.commit()
    except BaseException:
        # The load's own error is the one reported: a cleanup that fails too (the store locked, the disk full) is left for
        # the next load's leftover sweep rather than raised over it.
        with contextlib.suppress(Exception):
            _drop_rows(session_factory, dataset, None, only=version)
        raise
    removed = _drop_rows(session_factory, dataset, keep=version)
    return {
        "state": "loaded", "dataset": dataset, "version": version, "events": written, "replaced_version": replaced[0],
        "replaced_events": replaced[1], "old_rows_removed": removed, "leftovers_removed": leftovers, "tally": tally.as_dict(),
    }


def remove_release(session_factory: Callable[[], Session], dataset: str, *, version: str, events: int,
                   stopping: Callable[[], bool] = lambda: False) -> dict:
    """Remove the dataset's held release, on the person's explicit request (row 1152, R1098). Returns what happened.

    The person confirmed a release by its version and event count; when the pointer no longer names exactly that (a load or a
    restore moved it meanwhile) nothing is removed (``moved``). The pointer goes first, in one commit, so every reader stops
    seeing the release at once; its rows follow in batches. A Stop or a failure between batches leaves rows no pointer names:
    no reader sees them, and the next load or restore of the dataset clears them (its leftover sweep). Nothing else is removed,
    and nothing calls this but the person's request."""
    if dataset not in DATASETS:
        raise ValueError("unknown dataset")
    with session_factory() as s:
        row = s.get(ConflictDataset, dataset)
        if row is None or row.version != version or row.events != events:
            return {"state": "moved", "dataset": dataset, "version": version,
                    "held_version": row.version if row is not None else None,
                    "held_events": row.events if row is not None else None}
        s.delete(row)
        s.commit()
    removed = 0
    while not stopping():
        with session_factory() as s:
            ids = [r[0] for r in s.execute(select(EventRow.id).where(EventRow.dataset == dataset).limit(DELETE_BATCH))]
            if not ids:
                break
            s.execute(delete(EventRow).where(EventRow.id.in_(ids)))
            s.commit()
            removed += len(ids)
    with session_factory() as s:
        left = int(s.execute(select(func.count()).select_from(EventRow).where(EventRow.dataset == dataset)).scalar() or 0)
    return {"state": "removed", "dataset": dataset, "version": version, "events": events, "rows_removed": removed,
            "rows_left": left}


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
            out[ds] = {"held": False, "status": DATASETS[ds]}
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

