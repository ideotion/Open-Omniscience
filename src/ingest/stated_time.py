"""
The publication time a page states about itself, read before any date in its web address.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FAULT (Fable audit, A13a-15). htmldate looks for a date in the address first and returns it at once, so a page at
``/2026/12/20/a-story`` that states ``2026-12-20T23:30:00-05:00`` was stored as 2026-12-20 00:00: from about 14 hours late
to 36 hours early, and years off where the date in the address is an event's and not the publication day. Separately, it
reads only the DAY of a JSON-LD ``datePublished`` and of a ``<time datetime>``.

WHY NOT ``deferred_url_extractor=True``. It moves the address behind the page's tags, and those include ``modified_time``: a
page with a dated address that states only when it was last CHANGED would be stored as published then (measured). So
htmldate's own reading is left exactly as it was, and this module answers one narrower question first: does the page
state, in a field that means "published", when it was published?

WHAT COUNTS, in this order: a ``<meta>`` whose name means published; the ``datePublished`` of the page's own article in
JSON-LD; ``<time itemprop="datePublished">`` or ``<time pubdate>``. The first of them that carries a time of day wins,
provided its day agrees (within one day, the most a time zone can move it) with the first statement found; with no time
anywhere the first stated day wins. A plain ``<time datetime>`` says nothing about WHAT happened then, so it only adds
the time of day to a day already known, and only when it is the one ``<time>`` value on the page.

A page that states nothing usable leaves htmldate's reading, the address's day included. Where two articles are described
in one page's JSON-LD with different dates and neither names this page, none is taken: a guess would be a false fact.

Plain text scanning, no parser: this runs outside the extraction lock (:data:`src.ingest.extract._LXML_LOCK`) and never
touches libxml2. Every scan moves forward only, so a hostile page costs time in proportion to its size.
"""

from __future__ import annotations

import html as html_module
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

#: Meta names (``name`` or ``property``, lower case) that mean PUBLISHED. A subset of htmldate's
#: ``DATE_ATTRIBUTES``: names that can as well mean created, changed or merely "a date" (``date``, ``created``,
#: ``timestamp``, ``release_date``, ``meta``) are left to htmldate, whose reading of them is unchanged.
PUBLISHED_META = frozenset({
    "article.published", "article:published", "article:published_date", "article:published_time",
    "article:publicationdate", "bt:pubdate", "citation_publication_date", "cxenseparse:recs:publishtime",
    "date_published", "datepublished", "dc.date.issued", "dc.date.publication", "dcsext.articlefirstpublished",
    "dcterms.issued", "mediator_published_time", "og:article:published", "og:article:published_time",
    "og:datepublished", "og:pubdate", "og:publish_date", "og:published_time", "originalpublicationdate",
    "parsely-pub-date", "pubdate", "publication_date", "publish-date", "publish_date", "publish_time", "publishdate",
    "published-date", "published_date", "published_time", "publisheddate", "rbpubdate", "rnews:datepublished",
    "shareaholic:article_published_time", "twt-published-at", "vr:published_time",
})

#: Nothing before this is a web page's publication date (htmldate's own floor).
_EARLIEST = datetime(1995, 1, 1)
#: How far past now a stated moment may lie: a site's clock and its zone, never a planned date.
_FUTURE_SLACK = timedelta(days=1)
#: Bounds on one page: scripts read, characters of one script, JSON nodes walked, tags of one kind looked at.
_MAX_SCRIPTS, _MAX_SCRIPT_CHARS, _MAX_NODES, _MAX_TAGS = 40, 2_000_000, 5_000, 5_000
_MAX_TAG_CHARS = 4_000

_ATTR = re.compile(r"""([a-zA-Z_:][-\w:.]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?""")
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}$")
_ISO_TIME = re.compile(
    r"(\d{4}-\d{2}-\d{2})[T ]+(\d{2}):?(\d{2})(?::?(\d{2})(?:[.,]\d+)?)?\s*(Z|UTC|GMT|[+-]\d{2}(?::?\d{2})?)?$", re.I)
_MAIL_DATE = re.compile(r"(?:[A-Za-z]{3},\s*)?\d{1,2} [A-Za-z]{3} \d{4} \d{2}:\d{2}(?::\d{2})? (?:GMT|UTC|[+-]\d{4})$")


@dataclass(frozen=True)
class Stated:
    """One stated publication time. ``moment`` is naive: UTC when the page gave an offset, else as written."""

    moment: datetime
    day: date  # the day as the page wrote it, before any offset is applied
    has_time: bool
    without_offset: bool


def _parse(value: object) -> Stated | None:
    """A stated value, or None when it is not an unambiguous date (``03/04/2026`` is not read here) or not plausible."""
    if not isinstance(value, str):
        return None
    text = html_module.unescape(value).strip()
    if not 10 <= len(text) <= 64:
        return None
    try:
        if _ISO_DAY.match(text):
            written, has_time = datetime.fromisoformat(text), False
        elif (m := _ISO_TIME.match(text)) is not None:
            day, hour, minute, second, zone = m.groups()
            zone = (zone or "").upper()
            if zone in ("Z", "UTC", "GMT"):
                zone = "+00:00"
            elif zone:
                digits = zone[1:].replace(":", "").ljust(4, "0")
                zone = f"{zone[0]}{digits[:2]}:{digits[2:]}"
            written = datetime.fromisoformat(f"{day}T{hour}:{minute}:{second or '00'}{zone}")
            # Midnight with no offset is how a system with only a day fills in the time.
            has_time = bool(zone) or (written.hour, written.minute, written.second) != (0, 0, 0)
        elif _MAIL_DATE.match(text):
            written, has_time = parsedate_to_datetime(text), True
        else:
            return None
        aware = written.tzinfo is not None
        moment = written.astimezone(UTC).replace(tzinfo=None) if aware else written
    except (ValueError, OverflowError, TypeError):
        return None
    if not _EARLIEST <= moment <= datetime.now(UTC).replace(tzinfo=None) + _FUTURE_SLACK:
        return None
    return Stated(moment=moment, day=written.date(), has_time=has_time, without_offset=not aware)


def _without_comments(page: str) -> str:
    """``page`` without its ``<!-- -->`` parts (a commented-out tag states nothing). An unclosed one ends the page."""
    out, at = [], 0
    while True:
        start = page.find("<!--", at)
        if start < 0:
            out.append(page[at:])
            return "".join(out)
        out.append(page[at:start])
        end = page.find("-->", start + 4)
        if end < 0:
            return "".join(out)
        at = end + 3


def _tags(page: str, lowered: str, name: str) -> Iterator[tuple[dict[str, str], int]]:
    """``(attributes, position after the tag)`` of each ``<name ...>``, in page order."""
    opening, at, seen = f"<{name}", 0, 0
    while seen < _MAX_TAGS:
        start = lowered.find(opening, at)
        if start < 0:
            return
        at = start + len(opening)
        if at < len(page) and (page[at].isalnum() or page[at] == "-"):
            continue  # <metadata>, <time-ago>
        seen += 1
        end = page.find(">", at, at + _MAX_TAG_CHARS)
        if end < 0:
            continue
        attrs: dict[str, str] = {}
        for m in _ATTR.finditer(page, at, end):
            attrs.setdefault(m.group(1).lower(), next((g for g in m.groups()[1:] if g is not None), ""))
        at = end + 1
        yield attrs, at


def _meta(page: str, lowered: str) -> list[Stated]:
    """The page-level statements (``property``, ``name``), then the FIRST ``itemprop`` one: microdata is also how a page
    marks up the other articles and the comments it shows, so a later one may be somebody else's date."""
    page_level: list[Stated] = []
    item: Stated | None = None
    for attrs, _ in _tags(page, lowered, "meta"):
        value = attrs.get("content") or attrs.get("datetime")
        if any(attrs.get(k, "").strip().lower() in PUBLISHED_META for k in ("property", "name")):
            if (found := _parse(value)) is not None:
                page_level.append(found)
        elif item is None and attrs.get("itemprop", "").strip().lower() == "datepublished":
            item = _parse(value)
    return page_level if item is None else [*page_level, item]


def _type_rank(node: dict) -> int | None:
    """0 for an article, 1 for the web page that carries it, None for anything else (a video, a comment, a list)."""
    kinds = node.get("@type")
    names = [k.rsplit("/", 1)[-1] for k in (kinds if isinstance(kinds, list) else [kinds]) if isinstance(k, str)]
    if any(n.endswith("Article") or n in ("BlogPosting", "LiveBlogPosting", "SocialMediaPosting", "Report") for n in names):
        return 0
    return 1 if any(n in ("WebPage", "ItemPage") for n in names) else None


def _page_key(url: object) -> str | None:
    """A page address reduced to host and path, to tell whether a JSON-LD node is about THIS page."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").removeprefix("www.")
    return f"{host}{parts.path.rstrip('/')}" if host else None


def _json_ld(page: str, lowered: str, url: str | None) -> Stated | None:
    """The ``datePublished`` of the page's own article, or None when the page describes several and names none as its own."""
    here = _page_key(url)
    found: list[tuple[int, bool, Stated]] = []  # (type rank, names this page, value)
    scripts = nodes = 0
    for attrs, at in _tags(page, lowered, "script"):
        if attrs.get("type", "").split(";")[0].strip().lower() != "application/ld+json":
            continue
        scripts += 1
        end = lowered.find("</script", at)
        if end < 0 or scripts > _MAX_SCRIPTS:
            break
        if end - at > _MAX_SCRIPT_CHARS or lowered.find("datepublished", at, end) < 0:
            continue
        body = page[at:end].strip().removeprefix("//<![CDATA[").removeprefix("<![CDATA[")
        body = body.removesuffix("//]]>").removesuffix("]]>").strip().rstrip(";")
        try:
            pending = [json.loads(body, strict=False)]
        except (ValueError, RecursionError):
            continue
        while pending and nodes < _MAX_NODES:
            node = pending.pop()
            nodes += 1
            if isinstance(node, list):
                pending.extend(node)
                continue
            if not isinstance(node, dict):
                continue
            # Only the ways a page describes ITSELF are followed. A list, a related link, a citation or a comment describes
            # another page, and its date is not this page's.
            pending.extend(node[k] for k in ("@graph", "mainEntity", "mainEntityOfPage") if k in node)
            rank, value = _type_rank(node), _parse(node.get("datePublished"))
            if rank is None or value is None:
                continue
            about = node.get("mainEntityOfPage")
            names = [node.get("url"), node.get("@id"), about.get("@id") if isinstance(about, dict) else about]
            found.append((rank, here is not None and here in {_page_key(n) for n in names}, value))
    if any(own for _, own, _ in found):
        found = [f for f in found if f[1]]
    if not found:
        return None
    best = min(rank for rank, _, _ in found)
    values = {value for rank, _, value in found if rank == best}
    if len(values) == 1:
        return values.pop()
    timed = {v for v in values if v.has_time}
    # The same article written twice, once with its time: one day, one time.
    return timed.pop() if len(timed) == 1 and len({v.day for v in values}) == 1 else None


def _time_tags(page: str, lowered: str) -> tuple[Stated | None, Stated | None]:
    """``(a <time> marked as the publication, the page's only plain <time> with a time of day)``."""
    marked: Stated | None = None
    plain: set[Stated] = set()
    for attrs, _ in _tags(page, lowered, "time"):
        value = _parse(attrs.get("datetime"))
        if value is None:
            continue
        if "pubdate" in attrs or "datepublished" in attrs.get("itemprop", "").lower().split():
            marked = marked or value
        plain.add(value)
    only = plain.pop() if len(plain) == 1 else None
    return marked, only if only is not None and only.has_time else None


def stated_publication(page: str, *, url: str | None = None, known_day: date | None = None) -> Stated | None:
    """When the page itself says it was published, or None when it does not say (see the module docstring).

    ``known_day`` is the day htmldate found, used only to accept a plain ``<time>`` that falls on it.
    """
    page = _without_comments(page)
    lowered = page.lower()
    if len(lowered) != len(page):  # a letter whose lower case is longer would shift every position
        lowered = re.sub(r"[A-Z]", lambda m: m.group().lower(), page)
    statements = _meta(page, lowered)
    if (own := _json_ld(page, lowered, url)) is not None:
        statements.append(own)
    marked, only = _time_tags(page, lowered)
    if marked is not None:
        statements.append(marked)
    one_day = timedelta(days=1)
    if statements:
        first = statements[0]
        timed = next((s for s in statements if s.has_time and abs(s.day - first.day) <= one_day), None)
        if timed is not None:
            return timed
        return only if only is not None and only.day == first.day else first
    return only if only is not None and only.day == known_day else None
