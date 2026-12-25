"""
Article content extraction from HTML.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Uses trafilatura (robust boilerplate removal + metadata) instead of the old
generic-CSS-selector approach that silently produced "No Title / No Content".

Contract (PRODUCT_SYNTHESIS §3.7 "Transparency over graceful failure"): if a real
article body cannot be extracted, this returns ``None`` so the caller records an
explicit extraction failure -- it never fabricates a placeholder article.
"""

from __future__ import annotations

import logging
import os
import threading
import traceback
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import trafilatura
from dateutil import parser as date_parser
from trafilatura.settings import Document, set_date_params

from src.ingest import (
    date_patterns,  # noqa: F401 - bounds htmldate's text patterns when imported, before any page is read
    lock_stats,
)
from src.ingest.stated_time import stated_publication
from src.monitoring.native_inflight import native_call
from src.monitoring.secret_scrub import log_failure
from src.utils.publish_day import is_day_only

_LOG = logging.getLogger(__name__)


@dataclass
class ExtractedDoc:
    """A successfully extracted article."""

    title: str | None
    text: str
    published_at: datetime | None
    language: str | None
    author: str | None
    canonical_url: str | None
    #: The page's own site name (``og:site_name`` or the library's fallback), read only to recognise a site name glued
    #: to the title (row 803, :mod:`src.ingest.title_site_name`); never stored.
    site_name: str | None = None
    #: The page stated its publication time with no UTC offset, so ``published_at`` is the local time as written (row 804);
    #: the pipeline places it in the source's zone when that is certain (:mod:`src.ingest.publish_zone`).
    published_without_offset: bool = False


# Minimum number of characters of body text for a page to count as an article.
# Below this we treat extraction as failed rather than store a stub.
_MIN_BODY_CHARS = 200


def extensive_date_search_enabled() -> bool:
    """Is htmldate's last-resort free-text date hunt enabled? (OO_EXTENSIVE_DATE_SEARCH; off)

    P3 (2026-09-11). ``trafilatura.extract_metadata`` defaults ``extensive=True``, which
    switches TWO things on inside ``htmldate.find_date``: the element scan widens from a
    sensible element list to ``.//*``, and -- the expensive half -- a LAST RESORT walks
    every free-text segment of the page through ``dateparser``'s locale search.

    MEASURED on this tree (`collect_throughput_bench.py dates`), and the reason the
    default is OFF is not the speed:

    * Every STRUCTURED placement is unaffected: ``article:published_time``, JSON-LD
      ``datePublished``, ``<time datetime>`` and ``<span class="date">`` return the same
      date at the same cost with the flag either way. Nothing is traded there.
    * When the page has NO real publication date, the last resort does not return
      "unknown" -- it returns SOMETHING. A copyright footer became ``2019-01-01``, a
      sidebar of related articles became ``2011-01-12``, and a filler sentence in the body
      became ``2001-09-11``. Those are wrong publication dates, stored as this article's
      date, and they propagate into the timemap, the agenda and every trend. The bounded
      path returns ``None``, which is the true answer and one the app already renders
      honestly.
    * The cost is LANGUAGE-DEPENDENT, which matters for a collector that reads 12
      languages: ``custom_parse`` handles English shapes without ``dateparser``, so an
      English page pays little. A Spanish or Russian page carrying ~150 distinct textual
      dates measured 216 ms / 206 ms against 7 ms bounded -- ~30x, and the same order as
      the 434 ms recorded in the field profile, which this reproduces only once the page
      is non-English.

    WHAT IS ACTUALLY LOST, stated rather than glossed: a date that appears ONLY in an
    element outside htmldate's fast list (``<a class="date">``, ``<td class="date">``) or
    ONLY in free text. Those are real, correct dates the bounded path misses, and they are
    why this is a flag rather than a deletion -- ``OO_EXTENSIVE_DATE_SEARCH=1`` restores
    the old behaviour whole, with the fabrication risk above attached to it.
    """
    return os.getenv("OO_EXTENSIVE_DATE_SEARCH", "0") == "1"


#: ONE extraction at a time, process-wide. The process aborted (SIGABRT, no Python traceback) inside
#: ``lxml.html.document_fromstring`` under the collector's pool of ~50 workers, about one boot in
#: seven (2026-10-14: ``lxml/html/__init__.py:740`` <- ``trafilatura/utils.py:345`` <-
#: ``extract_article``). Who called ``abort()`` and why is NOT established (``docs/ledger/OPEN_QUEUE.md``,
#: "THE lxml SIGABRT"): no lxml 5.2-6.1.3, libxml2 2.12-2.15 or trafilatura report names it, and the
#: one loose match (trafilatura #840, fixed in 2.1.0) is a release older than the one that aborted.
#: What is known is that every parse, tree walk and tree release of the app's article HTML
#: (trafilatura, and inside it lxml, htmldate and justext) happens inside this one function's call
#: tree, so a lock around it makes concurrent use of libxml2 by that extraction impossible, whatever
#: the fault was. NOT covered: a library that reaches libxml2 on its own, which the walk in
#: ``tests/test_extract_lock.py`` cannot see. feedparser asks for libxml2's SAX driver first
#: (``PREFERRED_XML_PARSERS``) and uses it wherever the libxml2 Python bindings import (a system or
#: distro Python can have them, a pip venv has not), but only in the feed reader's own process since
#: row 1341 (OPEN_QUEUE, "THE lxml SIGABRT"). The lock covers the whole call, not only the parse: the
#: faulting frame may be where an earlier corruption surfaced. The trees die inside it on a return
#: (the result holds only text, so they go with the call's last local) and on a raise (the
#: traceback's frames are cleared and an AttributeError's object dropped before the lock is given
#: up, :func:`_release_frames`). An RLock, so a caller that nests extraction cannot deadlock itself.
#: COST, said so: one page that takes long (a 10 MiB nav-heavy page measured 85 s) now holds every
#: other extraction in the process, and nothing can time it out; the OPEN_QUEUE entry has the numbers
#: and what would change it.
_LXML_LOCK = threading.RLock()

#: Which path produced this thread's last extraction (row 462, #2418 OPEN-QUESTIONS Q2), read by :func:`extract_article`
#: once the lock is given up and counted per pass in :mod:`src.ingest.lock_stats` (``by_method``). Numbers only.
#: ``bare`` / ``bare_none``: the one-parse ``bare_extraction`` gave an article / no article; ``fallback`` /
#: ``fallback_none``: it raised (or returned an unexpected type) and the two-call ``extract`` path gave an article /
#: none; ``raised``: the extraction raised.
_OUTCOME = threading.local()


def extract_article(html: str, *, url: str | None = None) -> ExtractedDoc | None:
    """Extract an article from raw HTML, or return ``None`` if there isn't one.

    ``url`` improves trafilatura's metadata resolution (e.g. canonical link). One extraction runs
    at a time in the process (:data:`_LXML_LOCK`), whatever the number of collect workers; how long
    each waited and held is counted per pass in :mod:`src.ingest.lock_stats`, and its live gauge is
    marked three times around the lock (``asking`` before it, ``holding`` and ``released`` inside the hold).
    """
    if not html or not html.strip():
        return None
    asked = lock_stats.now()
    got = released = None
    _OUTCOME.value = None  # set by the path the extraction takes; still None only if it never ran (counted as ``other``)
    try:
        lock_stats.asking()
        with _LXML_LOCK:
            got = lock_stats.now()
            try:
                lock_stats.holding()
                # RC2's black box (src/monitoring/native_inflight.py): the next boot can say libxml2 was running when the
                # process aborted. Inside the lock, so a worker WAITING for it is not counted as in lxml; around the whole
                # call AND the release of the trees of a raising one (``_release_frames`` frees them, which is libxml2's
                # free), because the lock covers the parse, the walk and that release, and the faulting frame may be any
                # of them. Never raises, never swallows the body's exception.
                with native_call("lxml"):
                    try:
                        doc = _extract_locked(html, url=url)
                    except BaseException as exc:
                        _OUTCOME.value = "raised"
                        _release_frames(exc)
                        raise
            finally:
                released = lock_stats.released()
    finally:
        # After the lock is given up, so the statistic adds nothing to a hold; numbers only, never the URL.
        lock_stats.record(asked=asked, got=got, released=released, html=html, outcome=getattr(_OUTCOME, "value", None))
    # Outside the lock: plain text, no libxml2.
    return doc if doc is None else _with_stated_time(doc, html, url)


def _with_stated_time(doc: ExtractedDoc, html: str, url: str | None) -> ExtractedDoc:
    """``doc`` with the publication time the page states about itself, where it states one.

    htmldate returns a date in the ADDRESS before it reads the page, and reads only the day of a JSON-LD date, so the
    stated time was lost and an address date that is not the publication day won (:mod:`src.ingest.stated_time`, which
    also says why htmldate's own ``deferred_url_extractor`` is not the fix). A page that states nothing usable keeps the
    reading it had. A fault in the reading never costs the article."""
    known = doc.published_at
    try:
        stated = stated_publication(html, url=url)
    except Exception as exc:  # noqa: BLE001 - the date is metadata; the body is already extracted
        log_failure(_LOG, "reading the page's stated publication time failed", exc, level=logging.WARNING)
        return doc
    # A stated day never replaces a time already read for it (in UTC, so up to a day either way).
    if stated is not None and (stated.has_time or known is None or is_day_only(known) or abs(known.date() - stated.day) > timedelta(days=1)):
        doc.published_at, doc.published_without_offset = stated.moment, stated.without_offset
    return doc


def _release_frames(exc: BaseException) -> None:
    """Free what a raising extraction's frames still hold, while the lock is still held.

    An exception carries its traceback, and the traceback keeps every frame it passed through
    alive WITH its locals: ``bare_extraction``'s parsed trees among them. Left alone they are
    freed when the caller drops the exception, which is after the lock is given up (a worker's
    ``except`` clause in ``runner.py``), while another worker may be inside a parse. Clearing the
    frames drops the locals and keeps the traceback's lines (a ``NameError``'s "Did you mean" hint loses the candidates that came
    from the frame's locals; those from globals and builtins remain).
    The chain is walked because the fallback's exception carries the primary's as ``__context__``.
    An ``AttributeError`` also holds the object it failed on (``obj``, set by the interpreter), so that is dropped too;
    the message is unchanged, but Python's "Did you mean" hint, which it computes from that object, is no longer computed from the real
    one: it is not offered for most names, and for a name starting with ``_`` it is computed from ``None``'s attributes.
    NOT covered: a tree held in an exception's ``args`` or in ``StopIteration.value`` (nothing in the extraction path
    puts one there; ``tests/test_extract_lock.py`` pins the two cases it does see).
    """
    seen: set[int] = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        err = pending.pop()
        if err is None or id(err) in seen:
            continue
        seen.add(id(err))
        traceback.clear_frames(err.__traceback__)
        if isinstance(err, AttributeError):
            # The interpreter sets ``obj`` to the object whose lookup failed: on an lxml element that is the element, which keeps its whole document alive.
            err.obj = None
        pending += [err.__cause__, err.__context__]


def _extract_locked(html: str, *, url: str | None = None) -> ExtractedDoc | None:
    """The body of :func:`extract_article`; call it only with :data:`_LXML_LOCK` held."""
    # ONE parse, not two. ``extract`` and ``extract_metadata`` each called ``load_html``
    # on the same string, so every article was parsed twice; ``bare_extraction`` does the
    # metadata pass and the body pass off a single tree, in that order -- metadata first,
    # before the body extraction prunes it -- which is why sharing the parse is safe here
    # and would NOT have been safe by handing our own tree to the two public calls.
    #
    # ``date_extraction_params`` is not optional. ``Extractor`` defaults it to
    # ``set_date_params(extensive_search=True)``, and ``extract_metadata`` prefers a
    # supplied ``date_config`` over its own ``extensive`` argument -- so a switch to
    # ``bare_extraction`` that left this out would silently restore the unbounded date
    # hunt P3 removed, with no test failing and no line in the diff to see it in. The
    # flag is read ONCE per article, never per candidate date expression (the P2 shape).
    try:
        doc = trafilatura.bare_extraction(
            html,
            url=url,
            favor_recall=False,
            include_comments=False,
            include_tables=False,
            no_fallback=False,
            with_metadata=True,
            date_extraction_params=_date_params(),
        )
    except Exception:
        # A RAISE is a fault, not a verdict. ``bare_extraction`` RETURNS None for every
        # legitimate rejection it makes (no tree, too short, wrong language, duplicate)
        # and catches only TypeError/ValueError internally, so anything else escaping it
        # came from the metadata pass -- which, folded into one call, would now take the
        # article BODY with it. That is a worse failure than the one this saves: the
        # contract says None means "no article here", never "the byline parser threw".
        # So a fault falls back to the previous two-call path, which survives a metadata
        # fault with the body intact. It costs a second parse on a page that was already
        # exceptional, and never on the normal path -- a legitimate None returns straight
        # away rather than re-extracting every non-article page in a crawl.
        return _extract_resiliently(html, url=url)

    _OUTCOME.value = "bare_none"
    if doc is None:
        return None
    if not isinstance(doc, Document):
        # ``bare_extraction`` is typed ``Document | dict | None`` because of a DEPRECATED
        # ``as_dict`` parameter this call never passes, so today this branch cannot be
        # reached -- and it is a narrowing rather than a ``cast`` because the two differ
        # exactly when it matters. A cast asserts the union away and would turn an
        # upstream change into an AttributeError on a live collect pass; this lands on
        # the path that still works. The test that forces it is what keeps it from being
        # an unfalsifiable guard.
        return _extract_resiliently(html, url=url)
    text = doc.text
    if not text or len(text.strip()) < _MIN_BODY_CHARS:
        return None

    title = author = language = canonical = site_name = None
    without_offset = False
    published_at: datetime | None = None
    meta = doc
    if meta is not None:
        title = _clean(meta.title)
        author = _clean(meta.author)
        canonical = _clean(getattr(meta, "url", None))
        # trafilatura exposes language only when its detector is enabled; guard it.
        language = _clean(getattr(meta, "language", None))
        published_at = _parse_date(getattr(meta, "date", None))
        without_offset = published_at is not None and not _states_offset(getattr(meta, "date", None))
        site_name = _clean(getattr(meta, "sitename", None))

    _OUTCOME.value = "bare"
    return ExtractedDoc(
        title=title,
        text=text.strip(),
        published_at=published_at,
        language=language,
        author=author,
        canonical_url=canonical,
        site_name=site_name,
        published_without_offset=without_offset,
    )


def _extract_resiliently(html: str, *, url: str | None = None) -> ExtractedDoc | None:
    """The two-parse path, kept for the case the one-parse path cannot serve.

    This is what ``extract_article`` did before the parse was shared, unchanged: the body
    comes from its own call, and a metadata fault costs the metadata rather than the
    article. It is reached only when ``bare_extraction`` RAISES -- never on a legitimate
    ``None`` -- so the double parse is paid on an exceptional page and nowhere else.
    """
    text = trafilatura.extract(
        html,
        url=url,
        favor_recall=False,
        include_comments=False,
        include_tables=False,
        no_fallback=False,
    )
    _OUTCOME.value = "fallback_none"
    if not text or len(text.strip()) < _MIN_BODY_CHARS:
        return None
    title = author = language = canonical = site_name = None
    without_offset = False
    published_at: datetime | None = None
    try:
        meta = trafilatura.extract_metadata(html, default_url=url, date_config=_date_params())
    except Exception:
        meta = None
    if meta is not None:
        title = _clean(meta.title)
        author = _clean(meta.author)
        canonical = _clean(getattr(meta, "url", None))
        language = _clean(getattr(meta, "language", None))
        published_at = _parse_date(getattr(meta, "date", None))
        without_offset = published_at is not None and not _states_offset(getattr(meta, "date", None))
        site_name = _clean(getattr(meta, "sitename", None))
    _OUTCOME.value = "fallback"
    return ExtractedDoc(
        title=title,
        text=text.strip(),
        published_at=published_at,
        language=language,
        author=author,
        canonical_url=canonical,
        site_name=site_name,
        published_without_offset=without_offset,
    )


def _clean(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    return value or None


# htmldate's default output is the DAY ("%Y-%m-%d"), which threw away the time every structured placement
# carries (``article:published_time`` "2026-11-14T10:23:45+02:00"): field report 2026-11-14 section 5.5 found
# ~94% of stored publication times at exactly midnight. Asking for the time and the offset keeps them. A page
# that states only a day still comes back as that day at midnight, exactly as before.
_DATE_OUTPUT_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def _date_params() -> dict:
    """htmldate's parameters for one article: the default set (the extensive-search flag read ONCE here, see
    :func:`extensive_date_search_enabled`) plus an output format that keeps the time of day."""
    params = set_date_params(extensive_date_search_enabled())
    params["outputformat"] = _DATE_OUTPUT_FORMAT
    # trafilatura passes today's DATE as the latest allowed, which htmldate reads as today at 00:00: with
    # the time kept, every article published later today would be "in the future" and fall back to
    # midnight. So the latest allowed moment is stated as the END of the current day, htmldate's own
    # default (``htmldate.validators.get_max_date``). The clock is the MACHINE'S LOCAL wall clock, as
    # htmldate's is -- naive, never UTC -- and the bound is never widened past it. A stated offset ahead of
    # the machine is still kept: a moment a second old, written at +05:00 or +14:00 (its own date already
    # tomorrow), came back exactly with the machine at UTC-11, UTC-8, UTC, UTC+9 and UTC+14 (measured
    # 2026-11-23; pinned in tests/test_publish_time_row66.py). It is SET, never
    # popped: trafilatura 2.4.0 merges a supplied ``date_config`` over its own defaults, so a removed key
    # comes back as today's date and every time stated later than midnight is lost again.
    params["max_date"] = datetime.now().replace(hour=23, minute=59, second=59, microsecond=999999)
    return params


def _parse_date(value) -> datetime | None:
    """The publication moment as the store keeps every timestamp: naive UTC. A stated offset is applied
    (10:23 at +02:00 is 08:23 UTC), so the moment is right whatever zone the page was written in; a time
    with no offset, and a day with no time, are kept as written (:func:`_states_offset` tells which). Row 804:
    the pipeline then reads such a time in the source's zone when the catalogue makes that zone certain
    (:func:`src.ingest.publish_zone.place_naive_publish_time`); otherwise it stays as written and is read as
    UTC, which is wrong by the page's own offset: no field marks a time's zone as unknown."""
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = date_parser.parse(str(value))
        except (ValueError, OverflowError, TypeError):
            return None
    if parsed.tzinfo is not None and parsed.utcoffset() is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _states_offset(value) -> bool:
    """Did the page's date carry a UTC offset? (False also for a value that does not parse.)"""
    if isinstance(value, datetime):
        return value.utcoffset() is not None
    try:
        return date_parser.parse(str(value)).utcoffset() is not None
    except (ValueError, OverflowError, TypeError):
        return False
