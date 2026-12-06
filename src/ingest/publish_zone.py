"""
A publication time stated without a UTC offset, placed in the source's own time zone when that zone is certain.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 804 (field diagnostics 2026-12-06): the store keeps every timestamp as naive UTC, and a page that writes its local time
with no offset ("2026-11-14T10:23:45") was stored as if that were UTC (``extract._parse_date`` keeps it as written). Every
such article from a zone east of UTC came out hours late, some of them later than the moment they were fetched; west of UTC
the same error is hours early and does not show.

THE RULE. When the time had no offset and the catalogue gives the source a country, the time is read in that country's zone
if the country has ONE: every zone the tz database lists for it (``zone.tab``) gives that local time the same UTC moment.
A country of one zone qualifies; so does one whose zones agree at that moment (two zones with the same rules); a country
whose zones disagree (several offsets across its land) does not, and neither does a local time that is ambiguous or skipped
at a clock change (its two readings differ). The zone list is the ``tzdata`` package's ``zone.tab`` when it is installed
(``python-dateutil`` 2.9, the locked version, does not require it; 4.0 does), else the system's (``zoneinfo.TZPATH``). If
neither can be read, nothing changes: on Windows without ``tzdata`` the old reading stands.

NOT covered, said so: a time with no offset from a source with no country, an unknown code, or several zones stays as written
and is read as UTC: there is no column to mark it "zone unknown", and adding one is held (no schema change in this row). A
day without a time (stored at midnight) is never moved: shifting it would change the day shown. A real publication at
exactly local midnight is therefore left as written too. A reading later than the fetch (beyond five minutes of clock skew)
is refused and the time kept as written: the zone cannot be right for that page. A site that writes UTC without saying so, or an outlet catalogued in
one country that writes another country's time, is now shifted by its country's offset where it was right before; the field
data showed the opposite error, not this one. Applies to new articles only; stored times are not rewritten.
"""

from __future__ import annotations

import functools
import zoneinfo
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from zoneinfo import ZoneInfo


@functools.lru_cache(maxsize=1)
def _country_zones() -> dict[str, tuple[str, ...]]:
    """Zone names per ISO 3166 alpha-2 code (upper case), from the tz database's ``zone.tab``; empty if unreadable."""
    text = None
    try:
        text = resources.files("tzdata").joinpath("zoneinfo", "zone.tab").read_text(encoding="utf-8")
    except (OSError, ModuleNotFoundError, ValueError):
        for root in zoneinfo.TZPATH:  # the system's database, where ZoneInfo itself reads first
            try:
                text = Path(root, "zone.tab").read_text(encoding="utf-8")
                break
            except (OSError, ValueError):
                continue
    if text is None:
        return {}
    zones: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        cells = line.split("\t")
        if len(cells) >= 3:
            zones.setdefault(cells[0].strip().upper(), []).append(cells[2].strip())
    return {code: tuple(names) for code, names in zones.items()}


#: How far past the fetch a shifted moment may land and still be kept: clock skew between the site's clock, the zone
#: database and this machine. Five minutes; anything later than that is not a publication time this page can have had.
FETCH_SKEW = timedelta(minutes=5)


def place_naive_publish_time(
    moment: datetime | None, country: str | None, *, fetched_at: datetime | None = None
) -> datetime | None:
    """``moment`` (a local time written without an offset) as naive UTC in ``country``'s zone, when that is certain.

    Returns ``moment`` unchanged when it is not (see the module docstring), so the caller's old reading stands. Never
    shifts it to a moment later than ``fetched_at`` (plus :data:`FETCH_SKEW`): an article cannot have been published
    after it was fetched, so such a reading says the zone is wrong for this page, and the time is kept as written.
    """
    if moment is None or not country or moment.tzinfo is not None:
        return moment
    if (moment.hour, moment.minute, moment.second, moment.microsecond) == (0, 0, 0, 0):
        return moment  # a day without a time: never moved
    zones = _country_zones().get(country.strip().upper())
    if not zones:
        return moment
    readings: set[datetime] = set()
    try:
        for name in zones:
            zone = ZoneInfo(name)
            for fold in (0, 1):
                readings.add(moment.replace(tzinfo=zone, fold=fold).astimezone(UTC).replace(tzinfo=None))
    except (KeyError, ValueError, OSError, OverflowError):
        return moment
    if len(readings) != 1:
        return moment
    placed = readings.pop()
    if fetched_at is not None:
        fetched = fetched_at.astimezone(UTC).replace(tzinfo=None) if fetched_at.tzinfo is not None else fetched_at
        if placed > fetched + FETCH_SKEW:
            return moment
    return placed
