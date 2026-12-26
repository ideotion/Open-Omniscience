"""The convergence WATCH engine (ruling 2026-06-17 #3, ON by default).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A *watch* is a saved local condition: an FTS query + a threshold + a recent window.
The engine re-evaluates every ENABLED watch after each scrape pass; when the corpus
gains enough NEW matching articles in the window, the watch FIRES — recording a
``WatchMatch`` (the browsable history) and surfacing a "watch" Lead card. The user can
enable / edit / delete each watch (the Watches view).

By ruling, deliberately MINIMAL and honest:
  * LOCAL-ONLY — no notifications, no network, no telemetry, no escalation tiers
    beyond the single Lead card. Evaluation reads the corpus and writes only the two
    local tables.
  * fires on a real COUNT crossing a USER-SET threshold — never a fabricated urgency
    or score; the Lead card states the count + the query, nothing inflated.
  * fires only on genuinely NEW evidence — ``last_seen_ids`` records the previous
    firing set so a watch never re-alarms on the same articles every pass, and
    ``last_seen_hashes`` the content hash of each article it kept, so an article revised in
    place (a Wikipedia page, a law, a hazard, a statistics series) counts as new once (row 1248).
  * the matcher reuses the SAME search the user sees (FTS5 ``search_ids``), so a watch
    means exactly what searching for its query means -- which since `S04-07` (Q510 = a)
    includes the cross-language CONCEPT: a watch on "climate" watches the ring. That
    widens what INTERRUPTS the reader, so every watch row and every firing carries the
    disclosure naming the concept and its per-language members.
"""

from __future__ import annotations

import heapq
import json
import logging
from array import array
from bisect import bisect_left
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from src.database.maintenance import StatementTimeout
from src.database.models import Article, Watch, WatchMatch
from src.monitoring.secret_scrub import log_failure, record_text

_LOG = logging.getLogger(__name__)

# A matcher maps (session, query) -> the list of article ids matching the query, best
# first. Injectable so the firing logic is unit-testable without an FTS table. The production
# matchers (marked ``takes_window``) also take ``keep=``: every match is then streamed through it,
# unranked and unlimited, and the list they return is empty (row 1138).
Matcher = Callable[[Session, str], "list[int] | None"]

# The stored ids of the last firing, bounded; its highest id is the watch's mark: an in-window match above it was
# ingested since the watch last fired (row 1146).
_MAX_SEEN = 500
# Row 1248 (R1117 option C): the content hash (the stored ``Article.hash``) of each article a firing kept, the same at most
# _MAX_SEEN, as JSON ``{"<article id>": "<hash>"}``. A kept article whose hash has changed since was revised in place and
# counts as new once. NULL (every watch before this column, a merged one, an edited one) compares nothing: the first pass
# that finds it NULL only records, so an upgrade or a merge never fires a watch by itself.
# The ids a firing stores and carries (row 1138), newest first: the highest this many (latest ingested). It is the most
# the analysis window opens from an id list (``openAnalysisForIds`` in app-analysis.js keeps 5,000), so the set a
# surface names is the set it opens. Its COUNT is never capped ("a cap may bound which EXAMPLES are listed; it must
# never bound a displayed NUMBER", 2026-07-18), and every surface says when it opens fewer than it counts.
_MAX_FIRING_IDS = 5_000


def _ids_capped(n: object, ids: list[int]) -> bool:
    """Whether a firing opens fewer articles than it counts because of the :data:`_MAX_FIRING_IDS` cap (row 1138): the
    one gap every surface showing a firing discloses. Any other gap is not excused."""
    return isinstance(n, int) and n > len(ids) and len(ids) >= _MAX_FIRING_IDS


# Chunk size for the Article.id IN(...) date lookup in _recent_matching (audit finding
# 2026-07-17): the ids it reads can number far more than 999 (every match in the window
# for a filtered watch since row 1138; up to _MAX_CANDIDATES before) -- well past SQLite's historical ~999
# bound-variable ceiling used everywhere else in this codebase (_IN_CHUNK/
# GRAPH_ARTICLE_CAP/_FTS_ID_CHUNK/_BULK_ID_CHUNK). A broad watch query would otherwise
# raise "too many SQL variables" on EVERY scrape pass, silently swallowed by
# evaluate_watches's per-watch try/except -- so the watch would simply never fire again,
# with no visible error to the user.
_IN_CHUNK = 900


def watch_concept(session: Session, query: str):
    """The cross-language concept a watch query resolves to, or ``None`` (Q510 = a).

    Separate from the matcher because the WATCH ROW has to say what the watch now
    covers, and the row is built by a different call than the evaluation. Both read
    this, so the sentence on screen and the search that fires cannot disagree.

    ``None`` on any failure: a watch whose disclosure cannot be computed is still a
    watch, and blanking the panel to explain a query the reader can see would trade a
    caveat for an outage.
    """
    try:
        from src.analytics.equivalence import resolve_concept
        from src.analytics.queries import keyword_frequency

        return resolve_concept(query, expand=True, frequency=keyword_frequency(session))
    except Exception as exc:  # noqa: BLE001 - a disclosure must never break an evaluation pass
        if _deadline_stopped(exc):
            # R695: a bounded pass's stop, not a disclosure failure. Swallowed, the matcher would search the literal word only and
            # the watch would be stamped and remember that narrower set, so the next full pass would fire on the ring's other
            # languages as if they were new.
            raise
        return None


def _fts_matcher(session: Session, query: str, *, keep: Callable[[int], bool] | None = None) -> list[int] | None:
    """The production matcher: FTS5 ids for ``query`` (None = no positive constraint).

    Quarantined articles are excluded. A watch does not merely display a result --
    it INTERRUPTS the user with a Lead card, so raising an alert from content the
    app itself judged not-an-article is worse than returning it in a search list:
    it manufactures a signal out of nav soup. This also keeps the matcher's docstring
    promise that a watch "reuses the SAME search the user sees" true, since
    /api/articles and the omnibar both apply this condition.

    **Q510 = a: A WATCH ON "climate" WATCHES THE RING.** The expansion is passed here
    rather than at the callers for the same reason the quarantine gate is: this module's
    own promise is that a watch means exactly what searching for its query means, and
    `S04-07` made searching mean the CONCEPT. A matcher that kept searching the literal
    word would have quietly broken that promise the day the omnibar changed -- the watch
    would go on firing, on a narrower set than the search the user is looking at, with
    nothing anywhere to say the two had parted.

    It widens what INTERRUPTS the reader, so it is disclosed on the watch row
    (``watch_concept`` above) rather than being a silent change of meaning. One
    consequence is stated and not hidden: the first pass after this lands sees the
    ring's other-language articles as NEW, so a watch on a ringed term can fire once on
    evidence that was already in the corpus. That is the widening being real, and the
    row says what widened it.
    """
    from src.database.fts import search_ids

    return search_ids(
        session, query, exclude_quarantined=True, expand=watch_concept(session, query), **_every_match(keep)
    )


def _filtered_matcher(adv) -> Matcher:
    """The production matcher under a watch's advanced settings: the same search, with the
    watch's ``near`` / ``exact`` grammar settings.

    Quarantined items stay EXCLUDED even when the saved filters include them (Q617): the
    reason ``_fts_matcher`` gives holds here unchanged -- a firing interrupts the reader,
    and an alert raised on nav soup is worse than a row in a list. The filter still
    applies where the reader asked for it, when the saved search is re-opened."""
    from src.database.fts import search_ids

    def _m(session: Session, query: str, *, keep: Callable[[int], bool] | None = None) -> list[int] | None:
        return search_ids(
            session, query, exclude_quarantined=True,
            expand=None if adv.exact else watch_concept(session, query),
            near_default=adv.near, exact=adv.exact, **_every_match(keep),
        )

    _m.takes_window = True  # type: ignore[attr-defined]
    return _m


def _every_match(keep: Callable[[int], bool] | None) -> dict:
    """The search arguments of a windowed watch read (row 1138, R1081): every match, unranked, streamed through ``keep``.
    Without ``keep``, the search as it always was (the best ``MAX_CANDIDATES`` by relevance)."""
    if keep is None:
        return {}
    return {"keep": keep, "limit": -1, "ranked": False}


_fts_matcher.takes_window = True  # type: ignore[attr-defined]


class _IdSet:
    """A set of article ids held as one sorted ``array('q')``: 8 bytes an id, where a Python ``set`` of ints costs ~60."""

    __slots__ = ("_ids",)

    def __init__(self, ids: Iterable[int]) -> None:
        arr = array("q")
        last = None
        ordered = True
        for i in ids:  # straight from the cursor into the array: no list of Python ints for the whole read
            i = int(i)
            if last is not None and i < last:
                ordered = False
            arr.append(i)
            last = i
        # The reads ask SQLite for id order (its sorter, under the statement deadline and the memory guard), so this
        # sort runs only for an iterable handed in some other order.
        self._ids = arr if ordered else array("q", sorted(arr))

    def __contains__(self, aid: object) -> bool:
        if not isinstance(aid, int):
            return False
        k = bisect_left(self._ids, aid)
        return k < len(self._ids) and self._ids[k] == aid

    def __len__(self) -> int:
        return len(self._ids)


_NO_IDS = _IdSet(())

#: A stored date the date indexes may settle: it starts with a four-digit year, a two-digit month and a two-digit day.
#: An empty text, and any other text that sorts at or above the window's lower bound (an unpadded day, a word), is sent
#: to the row read, where the watch's own rule reads it as it always did; one that sorts below the bound (a number, a
#: leading space) is judged before the window, where the old rule failed the whole watch on it.
_WELL_FORMED = "GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'"


def _index_ids(session: Session, forced: bool, col: str, cond: str, **bound) -> Iterable[int]:
    """The ids of the articles whose ``col`` meets ``cond``, read from that column's index, in id order."""
    hint = f" INDEXED BY idx_article_{col}" if forced else ""
    sql = f"SELECT id FROM articles{hint} WHERE {cond} ORDER BY id"  # nosec B608 # col, hint and cond are literals here
    return (r[0] for r in session.execute(text(sql), bound))


def _date_indexes_forced(session: Session) -> bool:
    """Whether the window reads may be forced onto the two date indexes. Without statistics SQLite may answer a range on
    a date column by reading every article row (row 1117's lesson); a store without the indexes runs the same reads
    unforced."""
    from src.analytics.source_article_counts import _have

    return _have(session, "idx_article_published_at", "idx_article_created_at")


def _stored_text(cutoff_naive: datetime, days: int) -> str:
    """The cutoff moved by ``days``, written as a stored date is (a four-digit year, zero-padded), clamped to the first
    and last day a date can hold, so a window of any length compares as text the way its dates compare as dates."""
    try:
        d = cutoff_naive + timedelta(days=days)
    except OverflowError:
        d = datetime.min if days < 0 else datetime.max
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d} {d.hour:02d}:{d.minute:02d}:{d.second:02d}"


class _Undated:
    """The articles with no published date, which the window judges by their ingest date: read once per pass and shared
    by every window length (row 1138). Those with no ingest date either are always recent; those whose published or
    ingest date is an empty text go to the row read."""

    def __init__(self, session: Session) -> None:
        from sqlalchemy import func

        self.forced = _date_indexes_forced(session)
        self.top = int(session.query(func.max(Article.id)).scalar() or 0)  # before the ranges: see _DateWindow
        f = self.forced
        self.pub_none = _IdSet(_index_ids(session, f, "published_at", "published_at IS NULL"))
        self.pub_blank = _IdSet(_index_ids(session, f, "published_at", "published_at = ''"))
        if self.pub_none:
            none = self.pub_none
            self.made_none = _IdSet(i for i in _index_ids(session, f, "created_at", "created_at IS NULL") if i in none)
            self.made_blank = _IdSet(i for i in _index_ids(session, f, "created_at", "created_at = ''") if i in none)
        else:
            self.made_none = self.made_blank = _NO_IDS


class _DateWindow:
    """Which articles are in a watch's window, read from the two date indexes alone (row 1138, R1081).

    An article is recent when its published date, else its ingest date, is at or after the cutoff, or it has neither.
    Read as stored text against bounds a day either side of the cutoff, each index range gives ids that are SURELY in
    the window (a well-formed date beyond the upper bound) or on its EDGE (between the two, or a date text the indexes
    cannot read); the exact rule above is then asked of an edge article by reading its row, as the watch always did.
    Every range is index-only, sorted by SQLite and held as an :class:`_IdSet`. The ingest-date ranges are read only
    when some article has no published date, and kept only for those, the only ones they decide. What is held follows
    the articles published in the window plus the undated ones, not the library. Built once per pass for each window
    length, and only for a watch whose search matched something; dropped after the last watch of that length.

    An article committed after the window (or the pass's undated set) was read is in none of its ranges, so any id above
    the highest id seen when the first of them was read goes to the row read instead of being judged "out". An article
    re-dated, or deleted and its id reused, during the pass is judged by the dates read for the window (the next pass
    reads them again); a well-formed but impossible date beyond the upper bound (a 13th month) counts as in."""

    def __init__(self, session: Session, cutoff_naive: datetime, undated: _Undated) -> None:
        lo, hi = _stored_text(cutoff_naive, -1), _stored_text(cutoff_naive, 1)
        self.undated = undated
        self.top = undated.top  # read before every range of the pass
        f = undated.forced

        def ids(col: str, cond: str) -> _IdSet:
            return _IdSet(_index_ids(session, f, col, cond, lo=lo, hi=hi))

        self.pub_sure = ids("published_at", f"published_at >= :hi AND published_at {_WELL_FORMED}")
        self.pub_edge = ids("published_at", f"published_at >= :lo AND (published_at < :hi OR NOT published_at {_WELL_FORMED})")
        none = undated.pub_none
        if none:
            self.made_sure = _IdSet(
                i for i in _index_ids(session, f, "created_at", f"created_at >= :hi AND created_at {_WELL_FORMED}", hi=hi)
                if i in none
            )
            self.made_edge = _IdSet(
                i for i in _index_ids(
                    session, f, "created_at",
                    f"created_at >= :lo AND (created_at < :hi OR NOT created_at {_WELL_FORMED})", lo=lo, hi=hi,
                )
                if i in none
            )
        else:
            self.made_sure = self.made_edge = _NO_IDS

    def sort(self, aid: int) -> str:
        """``"in"``, ``"edge"`` (ask the row) or ``"out"`` for one article id."""
        u = self.undated
        if aid > self.top:
            return "edge"
        if aid in self.pub_sure:
            return "in"
        if aid in self.pub_edge or aid in u.pub_blank:
            return "edge"
        if aid not in u.pub_none:
            return "out"
        if aid in self.made_sure or aid in u.made_none:
            return "in"
        return "edge" if aid in self.made_edge or aid in u.made_blank else "out"


class _RowRead:
    """The window of a pass whose date indexes could not be read: every match goes to the row read (the old rule)."""

    @staticmethod
    def sort(aid: int) -> str:
        return "edge"


_ROW_READ = _RowRead()


class _PassWindows:
    """The windows one evaluation pass shares: the undated set once, a :class:`_DateWindow` per window length."""

    def __init__(self) -> None:
        self.undated: _Undated | None = None
        self.unreadable = False  # the date indexes failed once this pass: every later window reads rows too
        self.by_cutoff: dict[datetime, _DateWindow | _RowRead] = {}

    def window(self, session: Session, cutoff_naive: datetime) -> _DateWindow | _RowRead:
        found = self.by_cutoff.get(cutoff_naive)
        if found is not None:
            return found
        if self.unreadable:
            self.by_cutoff[cutoff_naive] = _ROW_READ
            return _ROW_READ
        try:
            if self.undated is None:
                self.undated = _Undated(session)
            made: _DateWindow | _RowRead = _DateWindow(session, cutoff_naive, self.undated)
        except Exception as exc:  # noqa: BLE001 - a window the indexes cannot give falls back to the rows, never to a miss
            if isinstance(exc, StatementTimeout) or _deadline_stopped(exc):
                raise  # the pass's deadline (R695): the watch stays unstamped
            log_failure(_LOG, "watch pass: the date indexes could not be read; the watches read their rows instead",
                        exc, level=logging.WARNING)
            self.unreadable = True
            made = _ROW_READ
        self.by_cutoff[cutoff_naive] = made
        return made

    def drop(self, cutoff_naive: datetime) -> None:
        self.by_cutoff.pop(cutoff_naive, None)


def _id_list(blob: str | None) -> list[int]:
    if not blob:
        return []
    try:
        loaded = json.loads(blob)
    except (ValueError, TypeError, RecursionError):  # stored text no writer of ours produces: no ids
        return []
    if not isinstance(loaded, list):
        return []
    # Only what a writer of ours stores: ids above 0 in SQLite's range. Anything else (a hand edit) reads as no ids.
    return [x for x in loaded if type(x) is int and 0 < x < 2**63]


def _hash_map(blob: str | None) -> dict[int, str] | None:
    """The kept articles' content hashes (row 1248), or None when none is recorded or the stored text is not a form a
    writer of ours produces: None compares nothing, so unreadable text never fires a watch."""
    if not blob:
        return None
    try:
        loaded = json.loads(blob)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(loaded, dict):
        return None
    out: dict[int, str] = {}
    for k, v in loaded.items():
        # at most 19 digits (2**63 has 19): a longer key is no id, and int() would refuse past 4,300 digits
        if not (isinstance(k, str) and k.isascii() and k.isdigit() and len(k) <= 19 and isinstance(v, str) and v):
            return None
        aid = int(k)
        if not 0 < aid < 2**63:
            return None
        out[aid] = v
    return out


def _hashes_of(session: Session, ids: Iterable[int]) -> dict[int, str]:
    """The stored content hash of each of ``ids`` still in the store. Every caller passes at most :data:`_MAX_SEEN` + 1
    ids (one IN list, far under SQLite's variable limit)."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = session.execute(select(Article.id, Article.hash).where(Article.id.in_(wanted))).all()
    return {int(aid): h for aid, h in rows if isinstance(h, str) and h}


def _hashes_blob(hashes: dict[int, str]) -> str | None:
    return json.dumps({str(a): hashes[a] for a in sorted(hashes)}) if hashes else None


def _revised(session: Session, recent: Iterable[int], mark: int | None, kept: dict[int, str] | None) -> set[int]:
    """Row 1248: the in-window matches the watch kept at its last firing whose content hash has changed since: revised in
    place, so new once. Only kept articles (at most :data:`_MAX_SEEN`) can be compared; a revised article the watch did not
    keep is not counted (the stated limit)."""
    if not kept or mark is None:
        return set()
    candidates = [a for a in recent if a <= mark and a in kept]
    if not candidates:
        return set()
    now = _hashes_of(session, candidates)
    return {a for a, h in now.items() if h != kept[a]}


# --------------------------------------------------------------------------- #
# CRUD (the Watches view: create / list / edit / enable-disable / delete)
# --------------------------------------------------------------------------- #
def _filters_blob(filters: dict | None) -> str | None:
    """The stored form of an advanced filter set, or None for "no advanced filter".

    Validated through the ONE definition (``AdvancedSearch``), so a watch can never hold a
    filter the search surfaces would read differently; a value no filter can mean raises
    ``ValueError`` (the API turns it into a 422) rather than being stored and ignored."""
    if not filters:
        return None
    from fastapi import HTTPException

    from src.api.search_filters import AdvancedSearch, _validated

    known = {k: v for k, v in filters.items() if k in AdvancedSearch.__dataclass_fields__}
    try:
        adv = _validated(AdvancedSearch(**known))
    except (HTTPException, TypeError) as exc:
        raise ValueError(getattr(exc, "detail", None) or record_text(exc)) from exc
    stored = adv.to_dict()
    if "near" in known:
        # An explicit distance is kept even when it equals the grammar's default: absent
        # means "the reader's own default", which may be a different number.
        stored["near"] = adv.near
    return json.dumps(stored, sort_keys=True) if stored else None


#: Row 1198: "no concept handed in" (``None`` is a real answer: no ring).
_NO_CONCEPT = object()


def _adv_of_blob(blob: str | None):
    """Row 1198: the ``AdvancedSearch`` a stored filter blob reads as (the default when none), for the save check."""
    from src.api.search_filters import AdvancedSearch

    return AdvancedSearch.from_dict(json.loads(blob) if blob else None)


def watch_filters(w: Watch):
    """The watch's advanced filter set (an ``AdvancedSearch``; the default when none)."""
    from src.api.search_filters import AdvancedSearch

    try:
        data = json.loads(w.filters) if w.filters else None
    except (TypeError, ValueError, RecursionError):
        data = None
    adv = AdvancedSearch.from_dict(data)
    if not (isinstance(data, dict) and "near" in data):
        # No distance stored: the reader's own default, exactly as a search that names
        # none reads it (Q612's note) -- so a watch and its view agree about NEAR.
        from src.api.search_filters import _near_preference

        adv.near = _near_preference()
    return adv


class WatchQueryShapeError(ValueError):
    """Row 1121: a watch query holding an exclusion no search can run; its text is a translation key (x12). Row 1198:
    also a query too long or nested too deep (:func:`watch_refusal_code` names which)."""


def watch_refusal_code(sentence: str) -> str:
    """Row 1198: the API code for a :class:`WatchQueryShapeError`'s sentence (one of the fixed translation keys)."""
    from src.database.fts import (
        EXCLUSION_SHAPE_CODE,
        QUERY_LIMIT_CODE,
        QUERY_TOO_DEEP,
        QUERY_TOO_LONG,
    )

    return QUERY_LIMIT_CODE if sentence in (QUERY_TOO_LONG, QUERY_TOO_DEEP) else EXCLUSION_SHAPE_CODE


def _refuse_exclusion_shape(query: str | None, session: Session | None = None, adv=None, concept=_NO_CONCEPT) -> None:
    """Row 1121: a watch whose query holds an exclusion no search can run ("climate OR -coal") would fail every pass;
    refused when saved (ValueError, a 422 at the API). Other parse errors keep their old handling."""
    from src.database.fts import (
        EXCLUSION_OF_EXCLUSIONS,
        EXCLUSIONS_IN_OR,
        NEAR_DEFAULT,
        QUERY_TOO_DEEP,
        QUERY_TOO_LONG,
        ExclusionShapeError,
        QueryTooComplexError,
        SearchQueryError,
        check_search_readable,
    )

    try:
        # Rendered, not only parsed (row 1198): a query inside the typed bounds whose MATCH SQLite's FTS5 parser cannot
        # read is refused here too, rather than saved to fail every pass. Rendered as the pass renders it: the same
        # variants, the excluded part, and the same expansion (the watch's concept, none under "exact"; with no
        # session, as if every word had a sibling, the deepest a concept renders it).
        exact = bool(getattr(adv, "exact", False))
        if exact:
            expand = None
        elif concept is not _NO_CONCEPT:
            expand = concept  # the caller's own watch_concept (the row reads it anyway)
        elif session is not None:
            expand = watch_concept(session, query or "")
        else:
            expand = lambda term: [term + "s"]  # noqa: E731
        check_search_readable(query, expand=expand, near_default=getattr(adv, "near", None) or NEAR_DEFAULT, exact=exact)
    except QueryTooComplexError as exc:
        from src.monitoring.secret_scrub import http_detail

        # Row 1198: a watch whose query is too long or nested too deep would fail every pass; refused when saved.
        said = http_detail(exc)
        raise WatchQueryShapeError(said if said in (QUERY_TOO_LONG, QUERY_TOO_DEEP) else QUERY_TOO_LONG) from None
    except ExclusionShapeError as exc:
        from src.monitoring.secret_scrub import http_detail

        # One of the two fixed sentences (translation keys); anything else is not shown as typed.
        said = http_detail(exc)
        raise WatchQueryShapeError(said if said in (EXCLUSIONS_IN_OR, EXCLUSION_OF_EXCLUSIONS) else EXCLUSIONS_IN_OR) from None
    except (SearchQueryError, RecursionError):
        pass


def create_watch(
    session: Session, *, name: str, query: str, threshold: int = 3, window_days: int = 7,
    enabled: bool = True, filters: dict | None = None,
) -> Watch:
    """Save a new watch. ``enabled`` defaults TRUE (the engine is ON by default, #3).

    ``threshold`` 0 is a SAVED SEARCH (Q606 = a): the same row, re-run on demand with
    its query and ``filters``, and never evaluated by the engine -- it has no count to
    cross, so it can never fire or surface a Lead card. A saved search may hold filters
    and no query text (every German article from these three sources, say)."""
    blob = _filters_blob(filters)
    _refuse_exclusion_shape(query, session, _adv_of_blob(blob))
    name = (name or "").strip() or (query or "").strip()[:120] or "watch"
    if not (query or "").strip() and not (int(threshold) == 0 and blob):
        raise ValueError("a watch needs a query condition")
    w = Watch(
        name=name[:120], query=(query or "").strip(),
        threshold=max(0, int(threshold)), window_days=max(1, int(window_days)),
        enabled=bool(enabled), filters=blob,
    )
    session.add(w)
    session.flush()
    return w


def list_watches(session: Session, *, history_limit: int = 5) -> list[dict]:
    """Every watch with its recent firing history (the Watches panel data). No score."""
    from src.monitoring.secret_scrub import http_detail

    out = []
    for w in session.execute(select(Watch).order_by(Watch.created_at.desc())).scalars():
        hist = (
            session.execute(
                select(WatchMatch).where(WatchMatch.watch_id == w.id)
                .order_by(WatchMatch.matched_at.desc()).limit(history_limit)
            ).scalars().all()
        )
        row = {**_watch_dict(w), "history": [_match_dict(m) for m in hist]}
        concept = watch_concept(session, w.query)
        # Row 1121: a watch saved before 0.7 with an exclusion no search can run ("climate OR -coal") now fails every pass;
        # the row says so (a translation key), rather than looking evaluated while it never fires. Row 1198: so does one a
        # pass cannot render for SQLite (checked with this row's own concept, as the pass expands it).
        try:
            _refuse_exclusion_shape(w.query, session, watch_filters(w), concept)
        except WatchQueryShapeError as exc:
            row["query_refused"] = http_detail(exc)
        except Exception as exc:  # noqa: BLE001 - a disclosure must never break the list
            import logging

            from src.monitoring.secret_scrub import log_failure

            log_failure(logging.getLogger(__name__), "watch row: query check failed", exc, level=logging.WARNING)
        # Q510's other half: the row DISCLOSES the ring. A watch that silently widened
        # what interrupts the reader would be the informed-consent rule broken on the one
        # surface that reaches out to them rather than waiting to be opened.
        disclosure = concept.disclosure() if concept is not None else None
        if disclosure is not None:
            row["cross_language"] = disclosure
        out.append(row)
    return out


def _watch_dict(w: Watch) -> dict:
    return {
        "id": w.id, "name": w.name, "query": w.query,
        "threshold": w.threshold, "window_days": w.window_days, "enabled": bool(w.enabled),
        # Q606 = a: threshold 0 is a saved search. The filters travel with the row so
        # re-opening it sends exactly what was saved.
        "saved_search": w.threshold == 0,
        "filters": watch_filters(w).to_dict(),
        "created_at": w.created_at.isoformat() if w.created_at else None,
        "last_evaluated_at": w.last_evaluated_at.isoformat() if w.last_evaluated_at else None,
        "last_matched_at": w.last_matched_at.isoformat() if w.last_matched_at else None,
    }


def _firing_ids(blob: str | None) -> list[int]:
    """A stored firing's ids as every surface opens them: the :data:`_MAX_FIRING_IDS` highest, newest first. A firing
    stored by an older version holds up to 20,000 ids, oldest first; read this way it opens its latest and, being longer
    than the cap, says so (row 1138)."""
    return heapq.nlargest(_MAX_FIRING_IDS, _id_list(blob))


def _match_dict(m: WatchMatch) -> dict:
    ids = _firing_ids(m.article_ids)
    return {
        "matched_at": m.matched_at.isoformat() if m.matched_at else None,
        "n_articles": m.n_articles, "new_articles": m.new_articles,
        "article_ids": ids, "ids_capped": _ids_capped(m.n_articles, ids),
    }


def _stored_filters_blob(stored: str | None) -> str | None:
    """A watch's stored filter set in today's stored form, so a re-save of the same filters is not read as a change.

    Stored text that is not a JSON object (unparseable, ``null``, a list) is read by watch_filters as the default
    set, so it compares as the default set here too: re-saving the default filters is then not a change.
    """
    if not stored:
        return None
    try:
        loaded = json.loads(stored)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(loaded, dict):
        return None
    try:
        return _filters_blob(loaded)
    except Exception:  # noqa: BLE001 - a stored set today's rules refuse (a merge, an older version, a hand edit)
        pass
    # Compared as the watch reads it: a set the reader takes as the default compares as the default; any other is never
    # equal to a valid set, so saving valid filters over it is a change and is never refused for the old value.
    from src.api.search_filters import AdvancedSearch

    try:
        adv = AdvancedSearch.from_dict(loaded)
    except Exception:  # noqa: BLE001 - the reader cannot read it either: never equal, so saving over it is a change
        return "\x00refused"
    if not adv.is_default:
        return "\x00refused"
    # The default set, but watch_filters keeps an explicit NEAR whenever the stored set names one (its own default),
    # and applies the reader's preference otherwise: compare as that, as _filters_blob keeps an explicit NEAR.
    return _filters_blob({"near": adv.near}) if "near" in loaded else None


def update_watch(session: Session, watch_id: int, **fields) -> Watch | None:
    """Edit a watch (name/query/threshold/window_days/enabled). Returns None if absent."""
    w = session.get(Watch, watch_id)
    if w is None:
        return None
    if "name" in fields and fields["name"]:
        w.name = str(fields["name"]).strip()[:120]
    new_query = "query" in fields and str(fields["query"]).strip()
    new_filters = fields.get("filters") is not None
    if new_query or new_filters:
        # Row 1198: the pair the pass will run, whichever half changed: a filters-only edit (dropping "exact") can make
        # the same query render deeper.
        adv = _adv_of_blob(_filters_blob(fields["filters"])) if new_filters else watch_filters(w)
        _refuse_exclusion_shape(str(fields["query"]) if new_query else w.query, session, adv)
    if new_query and new_query != w.query:
        w.query = str(fields["query"]).strip()
        w.last_seen_ids = None  # a different question: everything it matches is new to it (row 1146)
        w.last_seen_hashes = None  # and nothing kept to compare (row 1248)
    if "threshold" in fields and fields["threshold"] is not None:
        w.threshold = max(0, int(fields["threshold"]))
    if "filters" in fields and fields["filters"] is not None:
        blob = _filters_blob(fields["filters"])
        if blob != _stored_filters_blob(w.filters):
            w.last_seen_ids = None  # a different question: everything it matches is new to it (row 1146)
            w.last_seen_hashes = None  # and nothing kept to compare (row 1248)
        w.filters = blob
    if "window_days" in fields and fields["window_days"] is not None:
        w.window_days = max(1, int(fields["window_days"]))
    if "enabled" in fields and fields["enabled"] is not None:
        w.enabled = bool(fields["enabled"])
    session.flush()
    return w


def delete_watch(session: Session, watch_id: int) -> bool:
    w = session.get(Watch, watch_id)
    if w is None:
        return False
    session.delete(w)  # cascade removes its WatchMatch history
    session.flush()
    return True


def watch_history(session: Session, watch_id: int, *, limit: int = 50) -> list[dict]:
    rows = session.execute(
        select(WatchMatch).where(WatchMatch.watch_id == watch_id)
        .order_by(WatchMatch.matched_at.desc()).limit(limit)
    ).scalars().all()
    return [_match_dict(m) for m in rows]


# --------------------------------------------------------------------------- #
# Evaluation — the engine (runs after each scrape pass; ON by default)
# --------------------------------------------------------------------------- #
def _recent_matching(
    session: Session, query: str, window_days: int, matcher: Matcher, adv=None, *,
    cutoff_naive: datetime | None = None, windows: _PassWindows | None = None,
) -> array:
    """Article ids matching ``query`` whose date falls within ``window_days``.

    Uses published_at when present, else created_at (the ingest time) — so a freshly
    scraped article without a publication date still counts as recent evidence.

    ``adv`` is the watch's advanced filter set; its conditions narrow the matched ids in
    the same chunked lookup that reads the dates, so a watch saved from a filtered view
    fires on that view, never on the wider query.

    Row 1138 (R1081): with the production matchers every match is read, unranked, and only those the window can hold
    are kept as they stream by, so the count is exact however broad the query (it was the window among the best 20,000
    by relevance). The ids come back as an ``array('q')``, 8 bytes each. ``windows`` lets one pass share its undated set
    and a :class:`_DateWindow` between the watches of the same window length; ``cutoff_naive`` is the pass's cutoff.

    Cost: the match list of the query is read whole (streamed, never held), and a row is read for each match the date
    indexes cannot settle: those within a day of the cutoff, and, for a watch with advanced filters, every match in the
    window, since its conditions are asked of the row.
    """
    if cutoff_naive is None:
        cutoff_naive = (datetime.now(UTC) - timedelta(days=window_days)).replace(tzinfo=None)  # stored UTC is naive
    conds = adv.conditions(session) if adv is not None and not adv.is_default else []
    if conds:
        conds.append(Article.quarantined.isnot(True))
    recent = array("q")
    ids: Iterable[int]
    if getattr(matcher, "takes_window", False):
        shared = windows if windows is not None else _PassWindows()
        edge = array("q")

        def keep(aid: int) -> bool:
            # built on the first match, so a query that matches nothing reads no index
            where = shared.window(session, cutoff_naive).sort(aid)
            if where == "in" and not conds:
                recent.append(aid)
            elif where != "out":
                edge.append(aid)
            return False

        if matcher(session, query, keep=keep) is None:  # type: ignore[call-arg]
            return recent
        ids = edge
    else:
        ids = matcher(session, query) or []
    # The rows are read for the articles whose date the indexes could not settle (and for every candidate when the
    # watch has advanced filters). Each chunk is judged as it is read.
    pending = ids if isinstance(ids, (list, array)) else list(ids)
    for i in range(0, len(pending), _IN_CHUNK):
        chunk = [int(a) for a in pending[i : i + _IN_CHUNK]]
        rows = session.execute(
            select(Article.id, Article.published_at, Article.created_at).where(Article.id.in_(chunk), *conds)
        ).all()
        for aid, pub, created in rows:
            when = pub or created
            if when is not None and when.tzinfo is not None:
                when = when.replace(tzinfo=None)  # normalise: stored UTC is naive
            if when is None or when >= cutoff_naive:
                recent.append(aid)
    return recent


def evaluate_watches(
    session: Session, *, now: datetime | None = None, matcher: Matcher | None = None, flush: bool = True
) -> list[dict]:
    """Evaluate every ENABLED watch; fire those with new evidence over threshold.

    For each enabled watch: find the matching articles in its window, compute which are
    NEW since the last firing, and FIRE (record a WatchMatch + update the watch) when
    the in-window count is >= threshold AND there is at least one new article. Always
    stamps ``last_evaluated_at``. The caller owns the transaction (the single-writer
    gate serialises the flush). Returns the list of watches that fired this pass.

    R695: the pass may run under a statement deadline (Home's refresh bounds it as it bounds each producer). Its loop runs with
    autoflush off, so only reads run while the deadline can interrupt, and ``flush=False`` leaves the one flush to the caller, who
    makes it after the deadline has exited (an interrupted write would roll the session back). A deadline's stop
    (``StatementTimeout``, and ``MemoryShort`` with it) is never taken for one bad watch: it ends the pass, and the watches it did
    not reach keep their ``last_evaluated_at``, so none is recorded as checked when it was not. A firing recorded before the stop
    stays: it is true.
    """
    now = now or datetime.now(UTC)
    now_naive = now.replace(tzinfo=None)
    matcher = matcher or _fts_matcher
    # threshold 0 = a saved search (Q606): never evaluated, so it can never fire.
    with session.no_autoflush:
        fired = _evaluate_each(session, now_naive, matcher, StatementTimeout)
    if flush:
        session.flush()
    return fired


def _deadline_stopped(exc: BaseException) -> bool:
    """Whether ``exc`` is an enclosing statement deadline's stop rather than one watch's error (R695). Inside the deadline's block
    its stop arrives as the driver's own interrupt, ``OperationalError`` whose text is exactly ``interrupted`` (sqlite3 and
    sqlcipher3 alike), from the progress handler that only the deadline arms on the app's sessions: the deadline expired, or the
    memory guard on the same handler cut the read. Any other error, even one raised after the deadline expired, is the watch's own;
    the loop asks the deadline itself between watches. Never raises."""
    orig = getattr(exc, "orig", exc)
    return isinstance(exc, StatementTimeout) or str(orig).strip().lower() == "interrupted"


def _stop_if_spent(session: Session) -> None:
    """Raise ``StatementTimeout`` when an enclosing deadline has already expired (R695). The progress handler fires only inside a
    long statement, so a loop of short ones must ask between items, as ``deadline_expired`` says; without this, every watch after
    the bound would still run and be stamped."""
    from src.database.maintenance import deadline_expired

    if deadline_expired(session):
        raise StatementTimeout("the watch pass reached its deadline between watches")


def _lower_mark(w: Watch, top: int) -> None:
    """Row 1146: when a watch's mark is above the store's highest id, the newest articles were deleted since it was set
    and SQLite may hand their ids out again; lower it to the top, so an article that reuses one of them is new."""
    seen = _id_list(w.last_seen_ids)
    if seen and max(seen) > top:
        # An emptied store (top 0) keeps no mark: every article ingested later is new either way.
        w.last_seen_ids = json.dumps(sorted({a for a in seen if a <= top} | {top})) if top > 0 else None
        # Row 1248: a hash kept for a deleted id would compare a different article that reuses it.
        kept = _hash_map(w.last_seen_hashes)
        if kept is not None:
            w.last_seen_hashes = _hashes_blob({a: h for a, h in kept.items() if a <= top}) if top > 0 else None


def _pass_cutoff(pass_now: datetime, window_days: object) -> datetime | None:
    """The naive cutoff of a window length for one pass, or None when no date can hold it (a stored length out of range
    or not a number): that watch then fails alone, as it always did."""
    try:
        return (pass_now - timedelta(days=window_days)).replace(tzinfo=None)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None


def _evaluate_each(session: Session, now_naive: datetime, matcher: Matcher, stop: type[BaseException]) -> list[dict]:
    """:func:`evaluate_watches`' loop over the enabled watches. A ``stop`` (a deadline's) propagates; any other error is one
    bad watch's."""
    fired: list[dict] = []
    watches = session.execute(
        select(Watch).where(Watch.enabled.is_(True), Watch.threshold > 0)
    ).scalars().all()
    pass_now = datetime.now(UTC)
    from sqlalchemy import func

    # The store's highest id as the pass starts: a firing records it as the watch's mark (row 1146), so "new" means
    # ingested after that firing, whatever matched then.
    pass_top = int(session.query(func.max(Article.id)).scalar() or 0)
    windows = _PassWindows()
    # One cutoff per window length for the whole pass, so the watches sharing it share one _DateWindow. The watches of
    # one length run together (in their usual order otherwise), so one window is held at a time and dropped after the
    # last of them. A window length no date can hold stays that watch's own error, raised inside its try below.
    cutoffs = [_pass_cutoff(pass_now, w.window_days) for w in watches]
    # Shortest windows first (the latest cutoff; stable, so listed order within a length): the cheapest and most
    # time-sensitive are not the ones a deadline leaves for the next pass. A length no date can hold runs last.
    order = sorted(range(len(watches)), key=lambda k: cutoffs[k] or datetime.min, reverse=True)
    prev: datetime | None = None
    for k in order:
        w, cutoff = watches[k], cutoffs[k]
        _stop_if_spent(session)
        if prev is not None and prev != cutoff:
            windows.drop(prev)  # the watches of that length are done
        prev = cutoff
        _lower_mark(w, pass_top)  # before the watch's own read, so a watch that fails still has its mark kept true
        try:
            if cutoff is None:
                cutoff = (pass_now - timedelta(days=w.window_days)).replace(tzinfo=None)  # raises: this watch's error
            adv = watch_filters(w)
            if adv.is_default:
                recent = _recent_matching(session, w.query, w.window_days, matcher,
                                          cutoff_naive=cutoff, windows=windows)
            else:
                recent = _recent_matching(
                    session, w.query, w.window_days,
                    matcher if matcher is not _fts_matcher else _filtered_matcher(adv), adv,
                    cutoff_naive=cutoff, windows=windows,
                )
            # Row 1146: new = ingested since the watch last fired: above its mark (ids are given in ingest order). It was
            # "not among the 500 ids remembered", which past 500 matches counted old articles as new and fired the watch on
            # every pass. Counted, never listed. Ids only, never a clock: an ingest time can be ahead of the firing's (a
            # clock corrected, a merged article), and comparing them would count one article new on every pass. The cost
            # is the stated limit: ids reused after a delete and refilled past the old mark between two passes are not new.
            seen = _id_list(w.last_seen_ids)
            mark = max(seen) if seen else None
            n_new = len(recent) if mark is None else sum(1 for a in recent if a > mark)
            # Row 1248 (R1117 option C): a kept article whose stored content hash changed since the firing was revised in
            # place, and counts as new once (the firing below records its new hash). Only the kept articles are compared,
            # by the stored hash, never by a time. A watch with no hashes recorded compares nothing: an upgrade or a merge
            # never fires it by itself.
            kept = _hash_map(w.last_seen_hashes) if mark is not None else None
            if kept is not None:
                # only the ids a writer of ours keeps (at most _MAX_SEEN and the top), whatever length the stored text has,
                # so the comparison is one bounded read
                in_mark = set(heapq.nlargest(_MAX_SEEN + 1, set(seen)))
                kept = {a: h for a, h in kept.items() if a in in_mark}
            n_new += len(_revised(session, recent, mark, kept))
            fires = len(recent) >= w.threshold and n_new > 0
            listed = heapq.nlargest(_MAX_FIRING_IDS, recent) if fires else []
            # Row 1248: the hashes to remember, read here, before anything is changed and inside this watch's own try: a
            # read that fails is this watch's error alone, and a deadline that cuts it leaves the watch as it was.
            new_hashes: dict[int, str] | None = None
            if fires:
                new_hashes = _hashes_of(session, listed[:_MAX_SEEN])  # the articles this firing keeps
            elif mark is not None and kept is None:
                # The first pass that finds no hashes (after the update that added them) only records them, for the articles
                # the watch kept: those of its mark that it matches now (a mark also holds the store's top then, which it
                # may never have matched), at most _MAX_SEEN, so stored ids of any length cost one bounded read.
                marked = set(heapq.nlargest(_MAX_SEEN + 1, set(seen)))
                new_hashes = _hashes_of(session, heapq.nlargest(_MAX_SEEN, (a for a in recent if a in marked)))
        except stop:
            raise  # the pass's deadline, not this watch's fault: this watch stays unstamped (R695)
        except Exception as exc:  # noqa: BLE001 - one bad watch query must never break the pass
            if _deadline_stopped(exc):
                raise  # the deadline surfaces here as the driver's interrupt; statement_deadline names it on the way out (R695)
            log_failure(_LOG, "watch pass: one watch could not be evaluated", exc, level=logging.WARNING)
            w.last_evaluated_at = now_naive
            continue
        w.last_evaluated_at = now_naive
        if not fires and new_hashes is not None:
            w.last_seen_hashes = _hashes_blob(new_hashes)  # recorded, nothing counted (row 1248)
        if fires:
            # Row 1138: the COUNT is every match in the window; the ids kept with a firing are the _MAX_FIRING_IDS highest
            # (the latest ingested), newest first, so any surface that opens fewer still opens the latest. Every surface
            # says so when it opens fewer than it counts.
            m = WatchMatch(
                watch_id=w.id, matched_at=now_naive,
                n_articles=len(recent), new_articles=n_new,
                article_ids=json.dumps(listed),
            )
            session.add(m)
            w.last_matched_at = now_naive
            # Remember this firing set (bounded) so we only fire again on NEW evidence.
            # The 500 highest ids it fired on (the form older versions read) and the store's top: the largest is the mark.
            w.last_seen_ids = json.dumps(sorted(set(listed[:_MAX_SEEN]) | {pass_top}))
            # Row 1248: and the content hash of each kept article, to tell a later revision in place.
            w.last_seen_hashes = _hashes_blob(new_hashes or {})
            row = {"id": w.id, "name": w.name, "query": w.query,
                   "n_articles": len(recent), "new_articles": n_new,
                   "article_ids": listed, "ids_capped": _ids_capped(len(recent), listed)}
            # The Lead card is where a firing reaches the reader, so the concept travels
            # with it -- otherwise the card names a count over a set the reader cannot
            # reconstruct from the query it also shows them.
            _c = watch_concept(session, w.query)
            _d = _c.disclosure() if _c is not None else None
            if _d is not None:
                row["cross_language"] = _d
            fired.append(row)
    pos = {w.id: k for k, w in enumerate(watches)}
    fired.sort(key=lambda r: pos[r["id"]])  # the order the watches are listed in, whatever order they ran in
    return fired


def recent_fired_watches(session: Session, *, within_hours: int = 48, limit: int = 20) -> list[dict]:
    """Watches whose LATEST firing was within ``within_hours`` — the Lead-card source.

    Each entry carries the latest WatchMatch's count + article set so a card can open
    the exact articles. Counts only, no score.
    """
    cutoff = (datetime.now(UTC) - timedelta(hours=within_hours)).replace(tzinfo=None)
    out: list[dict] = []
    rows = session.execute(
        select(Watch).where(Watch.last_matched_at.is_not(None), Watch.last_matched_at >= cutoff)
        .order_by(Watch.last_matched_at.desc()).limit(limit)
    ).scalars().all()
    for w in rows:
        latest = session.execute(
            select(WatchMatch).where(WatchMatch.watch_id == w.id)
            .order_by(WatchMatch.matched_at.desc()).limit(1)
        ).scalars().first()
        if latest is None:
            continue
        row = {
            "id": w.id, "name": w.name, "query": w.query,
            "n_articles": latest.n_articles, "new_articles": latest.new_articles,
            "matched_at": latest.matched_at.isoformat() if latest.matched_at else None,
            "article_ids": _firing_ids(latest.article_ids),
        }
        row["ids_capped"] = _ids_capped(latest.n_articles, row["article_ids"])  # type: ignore[arg-type]
        _c = watch_concept(session, w.query)
        _d = _c.disclosure() if _c is not None else None
        if _d is not None:
            row["cross_language"] = _d
        out.append(row)
    return out
