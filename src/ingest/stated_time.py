"""
The publication time a page states about itself, read before any date in its web address.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FAULT (Fable audit, A13a-15). htmldate looks for a date in the address first and returns it at once, so a page at
``/2026/12/20/a-story`` that states ``2026-12-20T23:30:00-05:00`` was stored as 2026-12-20 00:00: from about 14 hours late
to 36 hours early, and years off where the date in the address is an event's and not the publication day. Separately, it
reads only the DAY of a JSON-LD ``datePublished``.

WHY NOT ``deferred_url_extractor=True``. It moves the address behind the page's tags, and those include ``modified_time``: a
page with a dated address that states only when it was last CHANGED would be stored as published then (measured). So
htmldate's own reading is left exactly as it was, and this module answers one narrower question first: does the page
state, in a field that means "published", when it was published?

WHAT COUNTS, by how surely it is about THIS page:

1. A ``<meta name|property>`` that means published: it describes the page. Trusted.
2. The ``datePublished`` of an article in JSON-LD. Trusted when the article names this page (its address or its canonical
   one) or names none. Where one names this page, only it is read, even when its own date is missing or unreadable. An
   article that names only ANOTHER page (a related story, the original of a syndicated one) may at most give the time of a
   day already known.
3. Microdata (``itemprop="datePublished"``, ``<time pubdate>``) marks up comments and related stories just as well, so it may
   at most give the time of a day already known, and only when the page holds one such value, one article and no comment.

A plain ``<time>`` is never read: it does not say WHAT happened then, and an "updated" or a comment's time stored as the
publication would be a wrong moment that looks exact. "A day already known" allows one day either way, the most a time zone
can move it. A page that states nothing usable leaves htmldate's reading, the address's day included.

One forward scan over the page's real tags: an attribute's value, a script, a comment or a text field that only LOOKS like a
tag states nothing, whoever wrote it. Plain text, no parser: it runs outside the extraction lock
(:data:`src.ingest.extract._LXML_LOCK`) and never touches libxml2. Every step moves forward only and the tags, the attributes
and the JSON read are bounded, so a hostile page costs time in proportion to its size.
"""

from __future__ import annotations

import html as html_module
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from itertools import islice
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
#: Bounds on one page: tags looked at, attributes of one tag, attributes in all, characters of one value or address, JSON-LD
#: scripts, characters of one of them, JSON nodes walked.
_MAX_TAGS, _MAX_TAG_ATTRS, _MAX_ATTRS, _MAX_VALUE, _MAX_ADDRESS = 200_000, 40, 50_000, 256, 4_096
_MAX_SCRIPTS, _MAX_SCRIPT_CHARS, _MAX_NODES = 40, 2_000_000, 5_000
_ONE_DAY = timedelta(days=1)

_OPENING = re.compile(r"<(?:(!--)|([a-zA-Z][a-zA-Z0-9:-]*+))")
#: To the ``>`` that ends a tag; one inside a quoted value does not. No match: the tag never ends, and neither does the page's
#: last tag for a browser, so the scan stops there.
_TAG_END = re.compile(r"""(?:[^>=]++|=\s*+(?:"[^"]*+"|'[^']*+')?+)*+>""")
_ATTR = re.compile(r"""([^\s=/>"']++)(?:\s*+=\s*+(?:"([^"]*+)"|'([^']*+)'|([^\s"'>]++)))?+""")
#: Elements whose content is text, never tags of this page.
_TEXT_CLOSE = {
    name: re.compile(f"</{name}(?=[\\s/>])", re.I)
    for name in ("script", "style", "textarea", "title", "template", "noscript", "iframe", "xmp", "noembed", "noframes")
}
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
    if not isinstance(value, str) or not 10 <= len(value) <= _MAX_VALUE:
        return None
    try:
        text = html_module.unescape(value).strip()
        if _ISO_DAY.match(text):
            written = datetime.fromisoformat(text)
        elif (m := _ISO_TIME.match(text)) is not None:
            day, hour, minute, second, zone = m.groups()
            zone = (zone or "").upper()
            if zone in ("Z", "UTC", "GMT"):
                zone = "+00:00"
            elif zone:
                digits = zone[1:].replace(":", "").ljust(4, "0")
                zone = f"{zone[0]}{digits[:2]}:{digits[2:]}"
            written = datetime.fromisoformat(f"{day}T{hour}:{minute}:{second or '00'}{zone}")
        elif _MAIL_DATE.match(text):
            written = parsedate_to_datetime(text)
        else:
            return None
        # Midnight as written is how a system that holds only a day fills in the time, with or without an offset. Its day is
        # the one written: moving it by the offset would turn a day into a moment nobody stated.
        has_time = (written.hour, written.minute, written.second) != (0, 0, 0)
        if not has_time:
            written = written.replace(tzinfo=None)
        aware = written.tzinfo is not None
        moment = written.astimezone(UTC).replace(tzinfo=None) if aware else written
    except (ValueError, OverflowError, TypeError):
        return None
    if not _EARLIEST <= moment <= datetime.now(UTC).replace(tzinfo=None) + _FUTURE_SLACK:
        return None
    return Stated(moment=moment, day=written.date(), has_time=has_time, without_offset=not aware)


@dataclass
class _Page:
    """What one scan of a page found."""

    metas: list[Stated] = field(default_factory=list)
    marked: set[Stated] = field(default_factory=set)
    scripts: list[str] = field(default_factory=list)
    addresses: set[str] = field(default_factory=set)
    articles: int = 0  # microdata items that are articles
    comments: bool = False  # microdata items that are comments


def _attributes(page: str, start: int, end: int) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in islice(_ATTR.finditer(page, start, end), _MAX_TAG_ATTRS):
        attrs.setdefault(m[1].lower(), next((g for g in m.groups()[1:] if g is not None), ""))
    return attrs


def _tags(page: str) -> Iterator[tuple[str, int, int, str]]:
    """``(name, attributes from, to, script text)`` of each real opening tag, in page order."""
    at = 0
    for _ in range(_MAX_TAGS):
        opening = _OPENING.search(page, at)
        if opening is None:
            return
        at = opening.end()
        if opening[1]:
            # A comment; ``<!-->`` and ``<!--->`` are empty ones. An unclosed comment ends the page.
            closed = page.find("-->", at - 2)
            if closed < 0:
                return
            at = closed + 3
            continue
        end = _TAG_END.match(page, at)
        if end is None:
            return
        name, start, at, text = opening[2].lower(), at, end.end(), ""
        if (closing := _TEXT_CLOSE.get(name)) is not None:
            close = closing.search(page, at)
            stop = close.start() if close is not None else len(page)
            if name == "script" and stop - at <= _MAX_SCRIPT_CHARS:
                text = page[at:stop]
            at = stop
        yield name, start, end.end() - 1, text


def _scan(page: str, url: str | None) -> _Page:
    out = _Page(addresses={key for key in (_page_key(url),) if key})
    budget = _MAX_ATTRS
    for name, start, end, text in _tags(page):
        # Attributes are read only where they can matter: these tags, and one that opens a microdata item.
        if name not in ("meta", "time", "link", "script") and page.find("itemtype", start, min(end, start + 2_000)) < 0:
            continue
        if name == "script" and ("datePublished" not in text or len(out.scripts) >= _MAX_SCRIPTS):
            continue
        attrs = _attributes(page, start, end)
        budget -= len(attrs) + 1
        if budget < 0:
            break
        kind = attrs.get("itemtype", "")[:_MAX_VALUE].rstrip("/").rsplit("/", 1)[-1]
        if kind:
            out.articles += _is_article(kind)
            out.comments = out.comments or "Comment" in kind
        if name == "script":
            if attrs.get("type", "").split(";")[0].strip().lower() == "application/ld+json":
                out.scripts.append(text)
        elif name == "link":
            if attrs.get("rel", "").strip().lower() == "canonical" and (key := _page_key(attrs.get("href"))):
                out.addresses.add(key)
        elif name in ("meta", "time"):
            value = _parse(attrs.get("content") or attrs.get("datetime"))
            if value is None:
                continue
            if name == "meta" and any(attrs.get(k, "").strip().lower() in PUBLISHED_META for k in ("property", "name")):
                out.metas.append(value)
            elif "datepublished" in attrs.get("itemprop", "").lower().split() or (name == "time" and "pubdate" in attrs):
                out.marked.add(value)
    return out


def _is_article(kind: str) -> bool:
    return kind.endswith("Article") or kind in ("BlogPosting", "LiveBlogPosting", "SocialMediaPosting", "Report")


def _type_rank(node: dict) -> int | None:
    """0 for an article, 1 for the web page that carries it, None for anything else (a video, a comment, a list)."""
    kinds = node.get("@type")
    names = [k.rsplit("/", 1)[-1] for k in (kinds if isinstance(kinds, list) else [kinds]) if isinstance(k, str)]
    if any(map(_is_article, names)):
        return 0
    return 1 if any(n in ("WebPage", "ItemPage") for n in names) else None


def _page_key(url: object) -> str | None:
    """A page address reduced to host and path, to tell whether a JSON-LD node is about THIS page."""
    if not isinstance(url, str) or len(url) > _MAX_ADDRESS:
        return None
    try:
        parts = urlsplit(url.strip())
        host, path = (parts.hostname or "").removeprefix("www."), parts.path.rstrip("/")
    except ValueError:
        return None
    return f"{host}{path}" if host and path else None  # a bare site address names no page


def _json_ld(page: _Page) -> tuple[Stated | None, bool]:
    """``(the article's datePublished, whether it can be about another page)``; None when the page does not settle it."""
    found: dict[str, list[tuple[int, Stated | None]]] = {"own": [], "unnamed": [], "other": []}
    nodes = 0
    for script in page.scripts:
        body = script.strip().removeprefix("//<![CDATA[").removeprefix("<![CDATA[")
        body = body.removesuffix("//]]>").removesuffix("]]>").strip().rstrip(";")
        try:
            pending = [json.loads(body, strict=False)]
        except (ValueError, RecursionError):
            continue
        while pending and nodes < _MAX_NODES:
            node = pending.pop()
            nodes += 1
            if isinstance(node, list):
                pending.extend(node[:_MAX_NODES])
                continue
            if not isinstance(node, dict):
                continue
            # Only the ways a page describes ITSELF are followed. A list, a related link, a citation or a comment describes
            # another page, and its date is not this page's.
            pending.extend(node[k] for k in ("@graph", "mainEntity", "mainEntityOfPage") if k in node)
            if (rank := _type_rank(node)) is None:
                continue
            about = node.get("mainEntityOfPage")
            names = {
                key for n in (node.get("url"), node.get("@id"), about.get("@id") if isinstance(about, dict) else about)
                if (key := _page_key(n))
            }
            whose = "own" if names & page.addresses else "other" if names else "unnamed"
            value = _parse(node.get("datePublished"))
            if rank == 0 or value is not None:  # the web page's own node often leaves the date to the article's
                found[whose].append((rank, value))
    # A node that names this page settles whose date counts, also when its own date cannot be read.
    group = next((name for name in ("own", "unnamed", "other") if found[name]), "own")
    dated = [(rank, value) for rank, value in found[group] if value is not None]
    if not dated:
        return None, False
    best = min(rank for rank, _ in dated)
    values = {value for rank, value in dated if rank == best}
    if len(values) > 1:
        # The same article written twice, once with its time: one day, one time. Anything else is not settled.
        timed = {v for v in values if v.has_time}
        if len(timed) != 1 or len({v.day for v in values}) != 1:
            return None, False
        values = timed
    return values.pop(), group == "other"


def stated_publication(text: str, *, url: str | None = None, known_day: date | None = None) -> Stated | None:
    """When the page itself says it was published, or None when it does not say (see the module docstring).

    ``known_day`` is the day already read for the page. A statement that may be about something else on it counts only
    within a day of the page's own first statement, or of ``known_day`` where it makes none.
    """
    page = _scan(text, url)
    statements = list(page.metas)
    unsure: list[Stated] = []
    article, other = _json_ld(page)
    if article is not None:
        (unsure if other else statements).append(article)
    if len(page.marked) == 1 and page.articles <= 1 and not page.comments:
        unsure.extend(page.marked)
    day = statements[0].day if statements else known_day
    if day is None:
        return None
    timed = [s for s in (*statements, *unsure) if s.has_time and abs(s.day - day) <= _ONE_DAY]
    # A time with its offset is a moment; one without depends on where the source is.
    best = next((s for s in timed if not s.without_offset), timed[0] if timed else None)
    return best or (statements[0] if statements else None)
