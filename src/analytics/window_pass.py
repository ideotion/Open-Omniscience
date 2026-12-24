"""One pass over the last weeks' mentions, for the pages that each read them whole (row 1535).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. The buried topics, the flooded topics, the manufactured emergence, the story propagation and the map's top words each
group the same few weeks of ``keyword_mentions`` in their own way, each in statements that stay open for the whole window and
sort it in memory. This module reads those weeks ONCE and answers all five.

SAME FIGURES, NOT NEW ONES. A page's own function still decides everything (its floors, its test, its order): it is handed the
counts it would have grouped for itself. ``tests/test_window_pass_row1535.py`` compares each page's whole answer with and
without a pass on random libraries.

HOW IT READS. By article, not by day. Every mention of an article carries the same day, source, country and city (they are the
article's own, written with it in one statement by ``store.index_article``), so ONE mention per article answers for those, and
the words and their counts come from ``ix_mention_article_count`` alone, which holds an article's words side by side. The pages'
own reads go by day or by word instead, and fetch each mention's row from wherever it lies in the largest table there is:
measured on 100,000 articles, 1.5 million mentions of 37 days cost 23 s of processor time that way and 3 s this way.

WHAT IT HOLDS. The words are taken in ranges of about :data:`ROWS_AT_ONCE` mentions, each packed in one 8-byte number, a few
ranges to a reading, and each range is sorted and settled word by word; what is kept after a range is only what a page can still show. Every statement is short, so no reader holds
the write-ahead log back.

WHICH ARTICLES. Those dated or first stored in the weeks read, by the two date indexes of ``articles``; the day that decides is
then the mention's own. An article's date can be filled in later (a restore), which is why its first storing counts too.

WHAT IT IS NOT. One snapshot: an article added while it runs is left out, and one analysed again meanwhile can be missed or
counted under two words (``src.database.query.windowed_group_counts`` says the same of itself). A caller that keeps an answer
throws it away when the corpus epoch moved meanwhile.
"""

from __future__ import annotations

import heapq
from array import array
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Any

from sqlalchemy.orm import Session

from src.database.models import MENTIONS_VIEW

#: How many mentions one range of words aims to have: about 40 bytes each while the range is sorted and counted.
ROWS_AT_ONCE = 1_000_000
#: How many ranges are read together, 8 bytes a mention: each reading goes through all the weeks' articles.
RANGES_AT_ONCE = 8
#: Articles per statement.
ARTICLES_AT_ONCE = 500
_SAMPLE = 1_500  # articles looked at to place the ranges
_COUNT_BITS = 16
_COUNT_CAP = (1 << _COUNT_BITS) - 1  # a word said this often in one article is read again, whole

_BURY, _RECENT, _PRIOR, _PROPAGATION, _MAP = 1, 2, 4, 8, 16


@dataclass(frozen=True)
class Windows:
    """The windows and floors of the pages, as their own defaults have them. A page that asks for others reads for itself."""

    bury_days: int = 30
    bury_min_articles: int = 25
    bury_min_sources: int = 5
    bury_max_topics: int = 60
    recent_days: int = 7  # the flood's and the emergence's
    prior_days: int = 30
    emergence_min_recent: int = 4
    flood_min_recent: int = 5
    propagation_days: int = 21
    propagation_min_sources: int = 3
    propagation_max_terms: int = 300
    map_days: int = 30
    map_top: int = 5


@dataclass
class Tallies:
    """What one pass counted. Each block is what the page's own queries return, in the order they return it."""

    windows: Windows
    today: date
    #: the story propagation counts its days from the UTC date, the other pages from the machine's own
    utc_today: date
    rows: int = 0
    #: buried topics: the articles of the window, by source; the topics over both count floors with their sources' counts
    bury_total: int = 0
    bury_articles: dict[int, int] = field(default_factory=dict)
    bury_topics: list[tuple[int, int, dict[int, int]]] = field(default_factory=list)
    #: flooded topics: the recent articles by source; the pairs over the recent floor
    recent_articles: dict[int, int] = field(default_factory=dict)
    flood_pairs: dict[int, dict[int, int]] = field(default_factory=dict)
    #: manufactured emergence: recent and prior articles of the words over the recent floor
    emergence_recent: dict[int, int] = field(default_factory=dict)
    emergence_prior: dict[int, int] = field(default_factory=dict)
    #: story propagation: the widest words with each outlet's first day; every source heard in the window
    propagation: list[tuple[int, dict[int, date]]] = field(default_factory=list)
    propagation_sources: set[int] = field(default_factory=set)
    #: the map: per country and per (city, country), the top words
    countries: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    cities: dict[tuple[str, str | None], list[tuple[int, int]]] = field(default_factory=dict)

    def must_cover(self, today: date, **asked: int) -> None:
        """Refuse a page that asks for another day, window or floor than the one counted: its answer would be a wrong one."""
        counted = self.utc_today if "propagation_days" in asked else self.today
        windows = asdict(self.windows)
        other = {k: v for k, v in asked.items() if windows[k] != v}
        if today != counted or other:
            raise ValueError(f"these counts are of {counted} and {self.windows}, not of {today} with {other}")

    def pairs_of(self, sources: Iterable[int]) -> Iterator[tuple[int, int, int]]:
        """``(source, keyword, articles)`` of the recent week, over its floor."""
        return ((sid, kid, n) for sid in sources for kid, n in self.flood_pairs.get(sid, {}).items())

    def bury_pairs(self, sources: set[int], keywords: set[int]) -> Iterator[tuple[int, int, int]]:
        """``(source, keyword, articles)`` of the buried topics' window."""
        return ((sid, kid, n) for kid, _n, by in self.bury_topics if kid in keywords for sid, n in by.items() if sid in sources)


class Stopped(RuntimeError):
    """The caller's ``should_stop`` said so between two ranges: nothing of the pass is usable."""


class _Best:
    """The ``size`` best ``(count, keyword id)``: the highest count first, the lowest id among equals."""

    __slots__ = ("heap", "size")

    def __init__(self, size: int) -> None:
        self.size = size
        self.heap: list[tuple[int, int, Any]] = []

    def takes(self, count: int, kid: int) -> bool:
        return len(self.heap) < self.size or (count, -kid) > self.heap[0][:2]

    def add(self, count: int, kid: int, what: Any = None) -> None:
        if len(self.heap) < self.size:
            heapq.heappush(self.heap, (count, -kid, what))
        elif self.takes(count, kid):
            heapq.heapreplace(self.heap, (count, -kid, what))

    def ordered(self) -> list[tuple[int, int, Any]]:
        return [(-k, c, w) for c, k, w in sorted(self.heap, key=lambda t: (-t[0], -t[1]))]


def read_window(
    session: Session, *, today: date | None = None, utc_today: date | None = None, windows: Windows | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Tallies:
    """Read the pages' recent weeks once. Raises :class:`Stopped` when ``should_stop`` answers true between two statements."""
    from src.analytics.queries import _hidden_predicate
    from src.database.outlet import OutletMap

    w = windows or Windows()
    out = Tallies(w, today or date.today(), utc_today or datetime.now(UTC).date())
    ask = _Asking(session, should_stop or (lambda: False))
    articles = _articles(ask, session, _Starts(w, out.today, out.utc_today))
    if not articles.ids:
        return out
    out.bury_total, out.bury_articles = articles.by_source(_BURY)
    _n, out.recent_articles = articles.by_source(_RECENT)
    primary = lru_cache(maxsize=None)(OutletMap(session).primary_id)
    heard = articles.by_source(_PROPAGATION)[1]
    out.propagation_sources = set(heard)
    best = _Kept(w)
    is_hidden = _hidden_predicate()
    for edges in _ranges(ask, articles.ids):
        ranges = _packed(ask, articles.ids, edges)
        while ranges:
            rows = sorted(ranges.pop(0))
            out.rows += len(rows)
            wanted = _settle(ask, rows, edges[0], articles, out, best, primary)
            del rows
            _settle_map(ask, wanted, best, is_hidden)
    out.bury_topics = best.bury.ordered()
    out.propagation = [(kid, first) for kid, _n, first in best.wide.ordered()]
    out.countries = {c: [(kid, n) for kid, n, _ in b.ordered()] for c, b in best.countries.items()}
    out.cities = {c: [(kid, n) for kid, n, _ in b.ordered()] for c, b in best.cities.items()}
    return out


class _Asking:
    """The session's short statements, each followed by handing its connection back and by the caller's stop."""

    def __init__(self, session: Session, should_stop: Callable[[], bool]) -> None:
        self._session = session
        self._should_stop = should_stop

    def __call__(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
        from src.database.query import release_between_pieces

        if self._should_stop():
            raise Stopped("the pass was stopped")
        rows = list(self._session.connection().exec_driver_sql(sql, parameters).fetchall())
        release_between_pieces(self._session)
        return rows


class _Starts:
    """The first day of each page's window, and the day after the last of those that end today."""

    def __init__(self, w: Windows, today: date, utc_today: date) -> None:
        self.end = today + timedelta(days=1)
        self.propagation_end = utc_today + timedelta(days=1)
        self.bury = today - timedelta(days=w.bury_days)
        self.recent = today - timedelta(days=w.recent_days)
        self.prior = self.recent - timedelta(days=w.prior_days)
        self.propagation = utc_today - timedelta(days=w.propagation_days)
        self.map = today - timedelta(days=w.map_days)

    def first(self) -> date:
        return min(self.bury, self.recent, self.prior, self.propagation, self.map)

    def of(self, day: date) -> int:
        """The windows ``day`` is in. The map's has no last day: a date after today is on it, as on the page."""
        mask = _MAP if day >= self.map else 0
        if self.propagation <= day < self.propagation_end:
            mask |= _PROPAGATION
        if day < self.end:
            mask |= (_BURY if day >= self.bury else 0) | (_RECENT if day >= self.recent else 0)
        if self.prior <= day < self.recent:
            mask |= _PRIOR
        return mask


@dataclass
class _Articles:
    """The articles of the weeks read, by position: which windows each is in, and what its mentions share."""

    ids: list[int] = field(default_factory=list)
    windows: list[int] = field(default_factory=list)
    days: list[date] = field(default_factory=list)
    sources: list[int | None] = field(default_factory=list)
    places: list[tuple[str | None, str | None]] = field(default_factory=list)  # (country, city)

    def by_source(self, window: int) -> tuple[int, dict[int, int]]:
        """The sourced articles of one window: how many, and how many of each source."""
        counts = Counter(sid for sid, mask in zip(self.sources, self.windows, strict=True) if mask & window and sid is not None)
        return sum(counts.values()), dict(counts)


def _json(ids: Iterable[int]) -> str:
    return "[" + ",".join(map(str, ids)) + "]"


def _dated_since(ask: _Asking, day: date) -> array[int]:
    """The ids of the articles dated or first stored on ``day`` or later, or the day before (a date is written with its hour)."""
    lo = (day - timedelta(days=1)).isoformat()
    ids = {r[0] for r in ask("SELECT id FROM articles WHERE coalesce(published_at, created_at) >= ?", (lo,))}
    ids.update(r[0] for r in ask("SELECT id FROM articles WHERE created_at >= ?", (lo,)))
    return array("q", sorted(ids))


def _articles(ask: _Asking, session: Session, starts: _Starts) -> _Articles:
    from src.analytics.quarantine_scope import not_counted_article_ids
    from src.database.stand_in import stand_in_article_ids

    left_out = not_counted_article_ids(session)
    # The map's own read leaves out only what is not counted; the others also leave out a mention kept for a lost article.
    stand_ins = stand_in_article_ids(session)
    ids = _dated_since(ask, starts.first())
    out = _Articles()
    places: dict[tuple[str | None, str | None], tuple[str | None, str | None]] = {}
    dates: dict[str, tuple[date, int]] = {}
    for i in range(0, len(ids), ARTICLES_AT_ONCE):
        for aid, day_text, sid, country, city in ask(_ONE_MENTION_EACH, (_json(ids[i : i + ARTICLES_AT_ONCE]),)):
            if day_text is None or aid in left_out:
                continue
            known = dates.get(day_text)
            if known is None:
                day = date.fromisoformat(str(day_text)[:10])
                known = dates[day_text] = (day, starts.of(day))
            mask = known[1] & (_MAP if aid in stand_ins else ~0)
            if mask:
                out.ids.append(aid)
                out.windows.append(mask)
                out.days.append(known[0])
                out.sources.append(sid)
                place = (country, city)
                out.places.append(places.setdefault(place, place))
    return out


_ONE_MENTION_EACH = (
    "SELECT a.value, m.observed_on, m.source_id, m.country, m.city FROM json_each(?) a "  # nosec B608 # a constant
    f"CROSS JOIN {MENTIONS_VIEW} m ON m.id = (SELECT x.id FROM {MENTIONS_VIEW} x WHERE x.article_id = a.value LIMIT 1)"
)


def _ranges(ask: _Asking, ids: list[int]) -> Iterator[list[int]]:
    """The edges of neighbouring ranges of keyword ids, up to :data:`RANGES_AT_ONCE` of them to read together, each with about
    :data:`ROWS_AT_ONCE` of these articles' mentions, placed by a sample."""
    sample = ids[:: max(1, len(ids) // _SAMPLE)]
    kids: list[int] = []
    for i in range(0, len(sample), ARTICLES_AT_ONCE):
        kids.extend(r[0] for r in ask(
            f"SELECT m.keyword_id FROM json_each(?) a CROSS JOIN {MENTIONS_VIEW} m ON m.article_id = a.value",  # nosec B608 # a constant
            (_json(sample[i : i + ARTICLES_AT_ONCE]),)))
    lowest = ask(f"SELECT min(keyword_id) FROM {MENTIONS_VIEW}")[0][0]  # nosec B608 # a constant
    highest = ask(f"SELECT max(keyword_id) FROM {MENTIONS_VIEW}")[0][0]  # nosec B608 # a constant
    if lowest is None:
        return
    kids.sort()
    parts = -(-len(kids) * len(ids) // (len(sample) * ROWS_AT_ONCE)) or 1
    edges = sorted({int(lowest), *(kids[len(kids) * n // parts] for n in range(1, parts)), int(highest) + 1})
    widest = 1 << (63 - _COUNT_BITS - len(ids).bit_length())  # what is left of 63 bits for the word
    at = 0
    while at < len(edges) - 1:
        if edges[at + 1] - edges[at] > widest:
            edges.insert(at + 1, edges[at] + widest)
        last = at + 1
        while last < len(edges) - 1 and last - at < RANGES_AT_ONCE and edges[last + 1] - edges[at] <= widest:
            last += 1
        yield edges[at : last + 1]
        at = last


def _packed(ask: _Asking, ids: list[int], edges: list[int]) -> list[array[int]]:
    """Each range's mentions, one number each: ``word - the first edge | article's position | count``, which sorts by word."""
    place = len(ids).bit_length()
    sql = (
        f"SELECT ((m.keyword_id - ?) << {place + _COUNT_BITS}) | ((a.key + ?) << {_COUNT_BITS}) | min(m.count, {_COUNT_CAP}) "  # nosec B608 # constants
        f"FROM json_each(?) a CROSS JOIN {MENTIONS_VIEW} m ON m.article_id = a.value "
        "WHERE m.keyword_id >= ? AND m.keyword_id < ?"
    )
    first, last = edges[0], edges[-1]
    inner = [(edge - first) << (place + _COUNT_BITS) for edge in edges[1:-1]]
    ranges = [array("q") for _ in edges[1:]]
    for i in range(0, len(ids), ARTICLES_AT_ONCE):
        rows = sorted(r[0] for r in ask(sql, (first, i, _json(ids[i : i + ARTICLES_AT_ONCE]), first, last)))
        cuts = [0, *(bisect_left(rows, edge) for edge in inner), len(rows)]
        for held, lo, hi in zip(ranges, cuts, cuts[1:], strict=False):
            held.extend(rows[lo:hi])
    return ranges


class _Kept:
    """What the pages can still show after the ranges read so far."""

    def __init__(self, w: Windows) -> None:
        self.top = w.map_top
        self.bury, self.wide = _Best(w.bury_max_topics), _Best(w.propagation_max_terms)
        self.countries: dict[Any, _Best] = {}
        self.cities: dict[Any, _Best] = {}


#: ``(the areas of one kind, area, mentions, word)``: a place on the map a word would take if the settings do not hide it.
_Wanted = tuple[dict[Any, _Best], Any, int, int]


def _settle(
    ask: _Asking, rows: list[int], lo: int, articles: _Articles, out: Tallies, best: _Kept, primary: Callable[[int], int]
) -> list[_Wanted]:
    """Count one range's words, one word after the other, and keep of each what a page can still show."""
    windows, sources, places, days, w = articles.windows, articles.sources, articles.places, articles.days, out.windows
    place = len(articles.ids).bit_length()
    word_shift, position = place + _COUNT_BITS, (1 << place) - 1
    floor = min(w.bury_min_articles, w.emergence_min_recent, w.flood_min_recent, w.propagation_min_sources)
    wanted: list[_Wanted] = []
    at, end = 0, len(rows)
    while at < end:
        word = rows[at] >> word_shift
        stop, following = at + 1, (word + 1) << word_shift
        while stop < end and rows[stop] < following:
            stop += 1
        kid = lo + word
        in_country: dict[Any, int] = {}
        in_city: dict[Any, int] = {}
        for packed in rows[at:stop]:
            i = (packed >> _COUNT_BITS) & position
            if windows[i] & _MAP:
                here = places[i]
                if here[0] is None and here[1] is None:
                    continue
                count = packed & _COUNT_CAP
                if count == _COUNT_CAP:
                    count = _whole_count(ask, articles.ids[i], kid)
                if here[0] is not None:
                    in_country[here[0]] = in_country.get(here[0], 0) + count
                if here[1] is not None:
                    city = (here[1], here[0])
                    in_city[city] = in_city.get(city, 0) + count
        for held, counted in ((best.countries, in_country), (best.cities, in_city)):
            for area, n in counted.items():
                top = held.get(area)
                if top is None or top.takes(n, kid):
                    wanted.append((held, area, n, kid))
        if stop - at >= floor:
            _settle_word(kid, [(packed >> _COUNT_BITS) & position for packed in rows[at:stop]], windows, sources, days, out, best, primary)
        at = stop
    return wanted


def _whole_count(ask: _Asking, article_id: int, keyword_id: int) -> int:
    found = ask(
        f"SELECT count FROM {MENTIONS_VIEW} WHERE article_id = ? AND keyword_id = ?", (article_id, keyword_id))  # nosec B608 # a constant
    return int(found[0][0]) if found else 0


def _settle_word(
    kid: int, positions: list[int], windows: list[int], sources: list[int | None], days: list[date], out: Tallies, best: _Kept,
    primary: Callable[[int], int],
) -> None:
    w = out.windows
    recent = prior = 0
    bury: dict[int, int] = {}
    flood: dict[int, int] = {}
    first: dict[int, date] = {}
    for i in positions:
        mask, sid = windows[i], sources[i]
        if mask & _RECENT:
            recent += 1
            if sid is not None:
                flood[sid] = flood.get(sid, 0) + 1
        elif mask & _PRIOR:
            prior += 1
        if sid is None:
            continue
        if mask & _BURY:
            bury[sid] = bury.get(sid, 0) + 1
        if mask & _PROPAGATION:
            outlet = primary(sid)
            seen = first.get(outlet)
            if seen is None or days[i] < seen:
                first[outlet] = days[i]
    articles = sum(bury.values())
    if articles >= w.bury_min_articles and len(bury) >= w.bury_min_sources:
        best.bury.add(articles, kid, bury)
    if recent >= w.emergence_min_recent:
        out.emergence_recent[kid] = recent
        if prior:
            out.emergence_prior[kid] = prior
    for sid, count in flood.items():
        if count >= w.flood_min_recent:
            out.flood_pairs.setdefault(sid, {})[kid] = count
    if len(first) >= w.propagation_min_sources:
        best.wide.add(len(first), kid, first)


def _settle_map(ask: _Asking, wanted: list[_Wanted], best: _Kept, is_hidden: Callable[[str | None], bool]) -> None:
    """Give the range's words their places on the map. A word the settings hide takes none, so its text is looked up first."""
    shown: set[int] = set()
    ids = sorted({kid for _held, _area, _n, kid in wanted})
    for i in range(0, len(ids), ARTICLES_AT_ONCE):
        for kid, text in ask("SELECT k.id, k.normalized_term FROM json_each(?) a CROSS JOIN keywords k ON k.id = a.value",
                             (_json(ids[i : i + ARTICLES_AT_ONCE]),)):
            if not is_hidden(text):
                shown.add(kid)
    for held, area, n, kid in wanted:
        if kid in shown:
            if area not in held:
                held[area] = _Best(best.top)
            held[area].add(n, kid)


def articles_by_source(session: Session, sources: list[int], lo: date, hi: date) -> Iterator[tuple[int, int]]:
    """``(source, its articles observed in [lo, hi))`` for each of ``sources``: one look at one mention per article.

    Counting the distinct articles of the mentions, as the flooded topics' own read does, reads every mention of those weeks.
    """
    from src.analytics.quarantine_scope import not_counted_article_ids
    from src.database.stand_in import stand_in_article_ids

    left_out = not_counted_article_ids(session) | stand_in_article_ids(session)
    ask = _Asking(session, lambda: False)
    dated = _dated_since(ask, lo)
    lo_text, hi_text = lo.isoformat(), hi.isoformat()
    for sid in sources:
        ids = [r[0] for r in ask("SELECT id FROM articles WHERE source_id = ?", (sid,))]
        ids = [aid for aid in ids if (i := bisect_left(dated, aid)) < len(dated) and dated[i] == aid and aid not in left_out]
        n = 0
        for i in range(0, len(ids), ARTICLES_AT_ONCE):
            n += sum(
                1 for _aid, day, of, _country, _city in ask(_ONE_MENTION_EACH, (_json(ids[i : i + ARTICLES_AT_ONCE]),))
                if of == sid and day is not None and lo_text <= str(day)[:10] < hi_text)
        if n:
            yield sid, n
