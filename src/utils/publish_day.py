"""
A publication time that is only a DAY: the one rule, read by every surface that orders or shows articles.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE RULE. ``Article.published_at`` at exactly 00:00:00 means "this day, no time known". The store has always written a day
that way (a page that states only a date, a date taken from a web address), and every publication time read from a web
page before 0.6.0 has that shape, so nothing needs to be marked or rewritten. ITS COST, accepted (coordinator, 2026-12-24): an article truly
published at exactly 00:00:00 UTC is read as day-only too. That claims less than is known, never more.

WHAT FOLLOWS. Within one day nothing can be said about the order of a day-only article and any other. So "who was first"
is asked of :func:`possible_firsts`, which returns every article that can have been the first: two or more of them mean the
question has no answer in this corpus, and the surface must say that instead of naming one. Between two articles that both
have a time, the order is known as before.

THE LIMIT, stated on screen with :func:`order_note`. Days are compared as they are stored. A day-only article's day is the
one its page wrote, in the page's own zone, while a stated time is stored in UTC, so near midnight the two can be one day
apart: a day-only article can still sit on the wrong side of a day boundary.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, time
from typing import Any

#: A full date in an address, as htmldate reads one: year, month and day with a separator between them.
_ADDRESS_DAY = re.compile(r"(?<!\d)(199\d|20[0-3]\d)[/_-]([01]?\d)[/_-]([0-3]?\d)(?!\d)")

#: The frame of the note every surface that claims an order shows beside it (x12 in the locale files).
ORDER_NOTE = (
    "Articles here with a date but no time: {n} of {total}. Their order within a day is not known. Of these, {address} have "
    "that date in their web address, which may not be the day they were published. Days are compared as stored, so around "
    "midnight UTC an article can be one day off."
)


def is_day_only(moment: datetime | None) -> bool:
    """Is this stored publication time a day without a time? (False for None: no date is a different fact.)"""
    return moment is not None and moment.time() == time(0, 0)


def shown_moment(moment: datetime | None) -> str | None:
    """``moment`` as text for a person or an export: ``2026-12-20`` when only the day is known, else the full ISO time."""
    if moment is None:
        return None
    return moment.date().isoformat() if is_day_only(moment) else moment.isoformat()


def shown_text(stored: object) -> str:
    """The same rule for a publication time already written as ISO text (a kept bulletin edition): midnight is cut off."""
    text = str(stored)
    return text[:10] if re.fullmatch(r"\d{4}-\d\d-\d\d[T ]00:00(:00(\.0+)?)?(Z|[+-]00:?00)?", text) else text


def is_address_day(moment: datetime | None, *addresses: str | None) -> bool:
    """Is this a day-only time whose day is the one written in the article's own address (or canonical address)?

    That is where such a day came from in 0.6.0 even when the page stated its time, and where it still comes from when the
    page states nothing. A page that stated the same day itself looks the same here, so this counts where the day CAN have
    come from the address.
    """
    if moment is None or not is_day_only(moment):
        return False
    day = (moment.year, moment.month, moment.day)
    for address in addresses:
        found = _ADDRESS_DAY.search(address or "")
        if found is not None and tuple(int(part) for part in found.groups()) == day:
            return True
    return False


def possible_firsts[T](items: Iterable[T], when: Callable[[T], datetime | None]) -> list[T]:
    """Every item that can have been the earliest, in the order given; undated items never are.

    On the earliest day, all day-only items and the earliest timed one (with any that share its moment). One item: it was
    the first. Several: which of them was first is not known.
    """
    dated = [(item, moment) for item in items if (moment := when(item)) is not None]
    if not dated:
        return []
    first_day = min(moment.date() for _, moment in dated)
    on_day = [(item, moment) for item, moment in dated if moment.date() == first_day]
    timed = [moment for _, moment in on_day if not is_day_only(moment)]
    earliest = min(timed) if timed else None
    return [item for item, moment in on_day if is_day_only(moment) or moment == earliest]


def order_note(rows: Sequence[tuple[datetime | None, Sequence[str | None]]]) -> dict[str, Any] | None:
    """The note for a surface that orders ``rows`` (``(published_at, addresses)``), or None when every date has a time.

    ``{"template", "vars", "text"}``: the frame and its counts, so the page can say it in the reader's language.
    """
    day_only = [(moment, addresses) for moment, addresses in rows if is_day_only(moment)]
    if not day_only:
        return None
    counts = {
        "n": len(day_only),
        "total": len(rows),
        "address": sum(1 for moment, addresses in day_only if is_address_day(moment, *addresses)),
    }
    return {"template": ORDER_NOTE, "vars": counts, "text": ORDER_NOTE.format(**counts)}
