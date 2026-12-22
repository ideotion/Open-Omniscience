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
    firing set so a watch never re-alarms on the same articles every pass.
  * the matcher reuses the SAME search the user sees (FTS5 ``search_ids``), so a watch
    means exactly what searching for its query means -- which since `S04-07` (Q510 = a)
    includes the cross-language CONCEPT: a watch on "climate" watches the ring. That
    widens what INTERRUPTS the reader, so every watch row and every firing carries the
    disclosure naming the concept and its per-language members.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.database.maintenance import StatementTimeout
from src.database.models import Article, Watch, WatchMatch
from src.monitoring.secret_scrub import record_text

# A matcher maps (session, query) -> the list of article ids matching the query, best
# first. Injectable so the firing logic is unit-testable without an FTS table.
Matcher = Callable[[Session, str], "list[int] | None"]

# Keep the stored "already reported" set bounded (one busy window's worth is plenty).
_MAX_SEEN = 500
# Chunk size for the Article.id IN(...) date lookup in _recent_matching (audit finding
# 2026-07-17): the default matcher (_fts_matcher -> search_ids) can return up to its own
# _MAX_CANDIDATES (20000, src/database/fts.py) -- well past SQLite's historical ~999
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


def _fts_matcher(session: Session, query: str) -> list[int] | None:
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
        session, query, exclude_quarantined=True, expand=watch_concept(session, query)
    )


def _filtered_matcher(adv) -> Matcher:
    """The production matcher under a watch's advanced settings: the same search, with the
    watch's ``near`` / ``exact`` grammar settings.

    Quarantined items stay EXCLUDED even when the saved filters include them (Q617): the
    reason ``_fts_matcher`` gives holds here unchanged -- a firing interrupts the reader,
    and an alert raised on nav soup is worse than a row in a list. The filter still
    applies where the reader asked for it, when the saved search is re-opened."""
    from src.database.fts import search_ids

    def _m(session: Session, query: str) -> list[int] | None:
        return search_ids(
            session, query, exclude_quarantined=True,
            expand=None if adv.exact else watch_concept(session, query),
            near_default=adv.near, exact=adv.exact,
        )

    return _m


def _id_list(blob: str | None) -> list[int]:
    if not blob:
        return []
    try:
        return [int(x) for x in json.loads(blob)]
    except (ValueError, TypeError):
        return []


def _loads_ids(blob: str | None) -> set[int]:
    return set(_id_list(blob))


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
    except (TypeError, ValueError):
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


def _match_dict(m: WatchMatch) -> dict:
    return {
        "matched_at": m.matched_at.isoformat() if m.matched_at else None,
        "n_articles": m.n_articles, "new_articles": m.new_articles,
        "article_ids": _id_list(m.article_ids),
    }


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
    if new_query:
        w.query = str(fields["query"]).strip()
    if "threshold" in fields and fields["threshold"] is not None:
        w.threshold = max(0, int(fields["threshold"]))
    if "filters" in fields and fields["filters"] is not None:
        w.filters = _filters_blob(fields["filters"])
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
    session: Session, query: str, window_days: int, matcher: Matcher, adv=None
) -> list[int]:
    """Article ids matching ``query`` whose date falls within ``window_days``.

    Uses published_at when present, else created_at (the ingest time) — so a freshly
    scraped article without a publication date still counts as recent evidence.

    ``adv`` is the watch's advanced filter set; its conditions narrow the matched ids in
    the same chunked lookup that reads the dates, so a watch saved from a filtered view
    fires on that view, never on the wider query.
    """
    ids = matcher(session, query)
    if not ids:  # None (no positive constraint) or [] (matched nothing) -> nothing fires
        return []
    conds = adv.conditions(session) if adv is not None and not adv.is_default else []
    if conds:
        conds.append(Article.quarantined.isnot(True))
    cutoff = datetime.now(UTC) - timedelta(days=window_days)
    cutoff_naive = cutoff.replace(tzinfo=None)  # stored datetimes are naive UTC
    rows: list[Any] = []
    for i in range(0, len(ids), _IN_CHUNK):
        chunk = ids[i : i + _IN_CHUNK]
        rows.extend(
            session.execute(
                select(Article.id, Article.published_at, Article.created_at)
                .where(Article.id.in_(chunk), *conds)
            ).all()
        )
    recent = []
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


def _evaluate_each(session: Session, now_naive: datetime, matcher: Matcher, stop: type[BaseException]) -> list[dict]:
    """:func:`evaluate_watches`' loop over the enabled watches. A ``stop`` (a deadline's) propagates; any other error is one
    bad watch's."""
    fired: list[dict] = []
    watches = session.execute(
        select(Watch).where(Watch.enabled.is_(True), Watch.threshold > 0)
    ).scalars().all()
    for w in watches:
        _stop_if_spent(session)
        try:
            adv = watch_filters(w)
            if adv.is_default:
                recent = _recent_matching(session, w.query, w.window_days, matcher)
            else:
                recent = _recent_matching(
                    session, w.query, w.window_days,
                    matcher if matcher is not _fts_matcher else _filtered_matcher(adv), adv,
                )
        except stop:
            raise  # the pass's deadline, not this watch's fault: this watch stays unstamped (R695)
        except Exception as exc:  # noqa: BLE001 - one bad watch query must never break the pass
            if _deadline_stopped(exc):
                raise  # the deadline surfaces here as the driver's interrupt; statement_deadline names it on the way out (R695)
            w.last_evaluated_at = now_naive
            continue
        w.last_evaluated_at = now_naive
        seen = _loads_ids(w.last_seen_ids)
        new_ids = [a for a in recent if a not in seen]
        if len(recent) >= w.threshold and new_ids:
            m = WatchMatch(
                watch_id=w.id, matched_at=now_naive,
                n_articles=len(recent), new_articles=len(new_ids),
                article_ids=json.dumps(sorted(recent)),
            )
            session.add(m)
            w.last_matched_at = now_naive
            # Remember this firing set (bounded) so we only fire again on NEW evidence.
            w.last_seen_ids = json.dumps(sorted(recent)[-_MAX_SEEN:])
            row = {"id": w.id, "name": w.name, "query": w.query,
                   "n_articles": len(recent), "new_articles": len(new_ids),
                   "article_ids": sorted(recent)}
            # The Lead card is where a firing reaches the reader, so the concept travels
            # with it -- otherwise the card names a count over a set the reader cannot
            # reconstruct from the query it also shows them.
            _c = watch_concept(session, w.query)
            _d = _c.disclosure() if _c is not None else None
            if _d is not None:
                row["cross_language"] = _d
            fired.append(row)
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
            "article_ids": _id_list(latest.article_ids),
        }
        _c = watch_concept(session, w.query)
        _d = _c.disclosure() if _c is not None else None
        if _d is not None:
            row["cross_language"] = _d
        out.append(row)
    return out
