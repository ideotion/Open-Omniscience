"""Super-group honest statistics (supergroups brief S1, 2026-07-18).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The maintainer's live-corpus export of Insights -> Groups (super-groups) found the
scaffold healthy but its totals BROKEN: a generic homograph-prone member (the plain
term "data") accounted for 85% of the "Artificial intelligence" group's headline
total while the total itself said nothing about it (row 1); the SAME underlying
keyword can be a plain FAMILY member AND separately covered by a RING member in the
SAME group, so summing every member's own total double-counts it (row 3); a member
(a ring like "logic") can legitimately sit in more than one group (Mathematics AND
Philosophy) with no disclosure that the totals overlap (row 2).

This module is the ONE primitive every super-group statistic reads: resolve a
group's members to their DISTINCT (deduped) keyword-id set FIRST, then compute
every stat from that set — never by summing per-member totals that might share
ids. Every payload MANDATORILY carries the two disclosures (dominance + cross-group
overlap) the field export proved are load-bearing, not optional decoration.

Perf discipline (the SQLCipher codec-order lesson): every query here reads only
``keyword_mentions``' small denormalised columns (keyword_id / count / observed_on /
source_id) or the ``keywords`` table's own small columns (id / normalized_term /
language) — never a keyword_mentions -> articles join, never the article content.

Counts and ratios only. NO composite score (the no-score key-walkers must pass on
every payload this module returns).
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

from src.monitoring.secret_scrub import log_failure

logger = logging.getLogger(__name__)

_IN_CHUNK = 600


def _chunks(seq: list, size: int = _IN_CHUNK):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def resolve_member_keyword_ids(
    db, member_rows: list[tuple[str, str | None]]
) -> dict[str, set[int]]:
    """member_key (``normalized_term``, the ring id for a ring member) -> the
    DISTINCT keyword ids it resolves to.

    A FAMILY member (``ring_id`` is ``None``) matches its own normalized term AND
    its morphological family (via ``canonical_key``); a RING member matches every
    one of the ring's cross-language terms (the super-ring model). Small-column
    queries only (id + normalized_term), never ``keyword_mentions``.

    ``canonical_key`` COLLAPSES A TRAILING POSSESSIVE, and nothing else. This
    docstring said "plural/possessive variants" until 2026-09-09; the plural half
    was never true of this function — ``families.canonical_key`` calls
    ``_strip_possessive_token`` on the last token and returns. Plurals are handled
    elsewhere in the family layer, not here. The claim mattered because it is what
    a caller reads when deciding whether a term-string path can stand in for this
    one: it cannot, and the reason is narrower and more specific than the docstring
    admitted (see ``GET /api/insights/supergroup-articles``, which exists because
    the Observatory's drill-through was resolving membership the other way).

    **A HIDDEN KEYWORD IS NOT A MEMBER'S KEYWORD (R111 step T2).** A keyword the stoplist
    hides (a shipped stopword or one of the user's exclusions) resolves to NO id
    here, so a group's totals, its rising test, its Observatory sky and its drill-through all
    leave it out together. 13 terms of the shipped rings were on the shipped list when this
    was written (`news`, `work`, `are` ...): left in, a group's share would have been driven
    by a word the rest of the app hides. The member keeps its other terms; one with no visible
    keyword resolves to an empty set, the same answer as a term the corpus never saw. The
    too-short / numeric rule is NOT applied: a member is a deliberate pick (`ai` is a family
    people add), and a length rule would empty their group without a word.
    """
    from src.analytics.equivalence import ring_meta
    from src.analytics.families import canonical_key
    from src.analytics.filters import hidden_set
    from src.database.models import Keyword

    hidden = hidden_set()

    term_to_keys: dict[str, set[str]] = {}
    canon_to_keys: dict[str, set[str]] = {}
    out: dict[str, set[int]] = {k: set() for k, _ in member_rows}
    for norm_key, ring_id in member_rows:
        if ring_id:
            meta = ring_meta(ring_id)
            for _lang, term in meta.members if meta else ():
                term_to_keys.setdefault(term, set()).add(norm_key)
        else:
            term_to_keys.setdefault(norm_key, set()).add(norm_key)
            canon_to_keys.setdefault(canonical_key(norm_key), set()).add(norm_key)

    if term_to_keys:
        for chunk in _chunks(list(term_to_keys)):
            for kid, norm in (
                db.query(Keyword.id, Keyword.normalized_term)
                .filter(Keyword.normalized_term.in_(chunk))
                .all()
            ):
                if norm in hidden:
                    continue
                for key in term_to_keys.get(norm, ()):
                    out[key].add(int(kid))
    if canon_to_keys:
        # A family's morphological variants (country<->countries): canonical_key is a
        # Python function, not a column, so this scan is unavoidable -- but only over
        # the small (id, normalized_term) columns, never mentions/content, and in
        # id-ordered chunks rather than one ``.all()`` of the whole table.
        from src.database.query import keyset_scan

        for kid, norm in keyset_scan(db.query(Keyword.id, Keyword.normalized_term), Keyword.id):
            if norm in hidden:
                continue
            keys = canon_to_keys.get(canonical_key(norm))
            if keys:
                for key in keys:
                    out[key].add(int(kid))
    return out


def distinct_ids(member_id_sets: dict[str, set[int]]) -> set[int]:
    """The DEDUPED union of every member's keyword ids -- a group's TRUE
    denominator (row 3): a keyword covered by two members in the SAME group
    counts once, never twice."""
    out: set[int] = set()
    for ids in member_id_sets.values():
        out |= ids
    return out


def member_overlaps(member_id_sets: dict[str, set[int]]) -> dict[str, list[str]]:
    """member_key -> the OTHER member keys in the SAME group sharing >= 1 keyword id
    (the within-group double-counting disclosure, row 3)."""
    keys = list(member_id_sets)
    pairs: dict[str, set[str]] = {k: set() for k in keys}
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            if member_id_sets[a] & member_id_sets[b]:
                pairs[a].add(b)
                pairs[b].add(a)
    return {k: sorted(v) for k, v in pairs.items()}


def cross_group_membership(
    groups: list[tuple[str, list[tuple[str, str | None]]]],
) -> dict[tuple[str, str | None], list[str]]:
    """(normalized_term, ring_id) -> the super-group NAMES that carry this exact
    member row, for every member that appears in MORE THAN ONE group (row 2: the
    "logic" ring legitimately sitting in both Mathematics and Philosophy). Pure,
    no DB -- just the scaffold's own membership rows. ``groups`` is
    ``[(group_name, [(normalized_term, ring_id), ...]), ...]``."""
    by_member: dict[tuple[str, str | None], list[str]] = {}
    for name, members in groups:
        for norm, ring_id in members:
            by_member.setdefault((norm, ring_id), []).append(name)
    return {k: v for k, v in by_member.items() if len(v) > 1}


def _per_id_mentions(
    db, keyword_ids, lo: date | None = None, hi: date | None = None
) -> dict[int, int]:
    """Per-keyword-id summed mention COUNT, optionally windowed on observed_on.
    Reads only the denormalised keyword_mentions.count -- no article decrypt. A quarantined article's mentions are
    left out (R101), as the rollup serve this stands in for leaves them out."""
    from sqlalchemy import func

    from src.analytics.law_slice import not_a_law_text
    from src.analytics.quarantine_scope import not_counted
    from src.database.derived_views import KeywordMentionRead

    out: dict[int, int] = {}
    ids = sorted(keyword_ids)
    if not ids:
        return out
    for chunk in _chunks(ids):
        q = db.query(
            KeywordMentionRead.keyword_id, func.coalesce(func.sum(KeywordMentionRead.count), 0)
        ).filter(KeywordMentionRead.keyword_id.in_(chunk), not_counted(KeywordMentionRead.article_id))  # R101
        if lo is not None:
            q = q.filter(KeywordMentionRead.observed_on >= lo)
        if hi is not None:
            q = q.filter(KeywordMentionRead.observed_on < hi)
        if lo is not None or hi is not None:
            q = q.filter(not_a_law_text(KeywordMentionRead.article_id))  # R1179: over a period only, as the rollup serves it
        for kid, total in q.group_by(KeywordMentionRead.keyword_id).all():
            out[int(kid)] = int(total or 0)
    return out


def _distinct_source_count(db, keyword_ids) -> int:
    from src.database.derived_views import KeywordMentionRead
    from src.database.outlet import OutletMap
    from src.analytics.quarantine_scope import not_counted
    from src.database.stand_in import not_a_stand_in_article_id

    ids = sorted(keyword_ids)
    if not ids:
        return 0
    # OUTLETS, not feeds: two feeds of one site are one voice (row J, R146), and this is the breadth every galaxy and
    # group is ranked by -- the Observatory's radius reads it.
    outlets = OutletMap(db)
    seen: set[str] = set()
    for chunk in _chunks(ids):
        for (sid,) in (
            db.query(KeywordMentionRead.source_id)
            # a mention kept for a lost article is no independent outlet: this is the breadth every galaxy and group is ranked by
            .filter(
                KeywordMentionRead.keyword_id.in_(chunk),
                KeywordMentionRead.source_id.isnot(None),
                not_a_stand_in_article_id(KeywordMentionRead.article_id),
                not_counted(KeywordMentionRead.article_id),  # R101: a page judged not an article is no outlet's voice
            )
            .distinct()
        ):
            seen.add(outlets.key(int(sid)))
    return len(seen)


def _language_breakdown(db, keyword_ids, per_id_mentions: dict[int, int]) -> dict[str, int]:
    """Language -> summed mentions, for the group's distinct id set. A keyword's
    OWN stored language (the same field the app already treats as authoritative
    for a single keyword); unknown-language mentions are honestly bucketed '?'."""
    from src.database.models import Keyword

    ids = sorted(keyword_ids)
    out: dict[str, int] = {}
    if not ids:
        return out
    for chunk in _chunks(ids):
        for kid, lang in db.query(Keyword.id, Keyword.language).filter(Keyword.id.in_(chunk)):
            lg = (lang or "").strip().lower() or "?"
            out[lg] = out.get(lg, 0) + per_id_mentions.get(int(kid), 0)
    return out


def _windowed_sum(db, keyword_ids, lo: date, hi: date) -> int:
    """The summed mention count over ``keyword_ids`` for the half-open window
    ``[lo, hi)``. Prefers the opt-in ``keyword_daily`` rollup serve (the SAME
    windowed machinery ``queries.trending`` uses — never rebuilt here), which
    returns a whole-corpus per-keyword dict we subset to the ids we need;
    falls back to a direct denormalised ``keyword_mentions`` scan on ANY miss
    (not opted in, not built yet, a bind mismatch, or any error)."""
    if keyword_ids:
        from src.analytics import rollup_serve

        served = rollup_serve.windowed_counts(db, lo=lo, hi=hi - timedelta(days=1))
        if served is not None:
            return sum(served.get(kid, 0) for kid in keyword_ids)
    return sum(_per_id_mentions(db, keyword_ids, lo, hi).values())


def daily_series(db, keyword_ids, *, days: int, today: date | None = None) -> list[dict]:
    """Daily mention-count series (``[{"date", "count"}]``) for a group's DISTINCT
    keyword-id set over the last ``days`` days -- the S1.5 sparkline substrate.

    Summed over the SAME deduped id set ``group_total``/``group_rate`` use (never a
    per-member sum of each member's own series, which would reintroduce the row-3
    double count at the chart level while the headline number stays honest). Days
    with zero mentions are omitted (no interpolation), matching the existing
    ``trend``/``_window_daily_series`` convention. Small-column keyword_mentions
    scan only, bounded by ``days`` and the group's own (typically small) id set."""
    from sqlalchemy import func

    from src.analytics.law_slice import dated_by_day
    from src.database.derived_views import KeywordMentionRead

    ids = sorted(keyword_ids)
    if not ids:
        return []
    today = today or date.today()
    lo = today - timedelta(days=days)
    agg: dict[str, int] = {}
    for chunk in _chunks(ids):
        rows = (
            db.query(
                KeywordMentionRead.observed_on, func.coalesce(func.sum(KeywordMentionRead.count), 0)
            )
            .filter(KeywordMentionRead.keyword_id.in_(chunk), KeywordMentionRead.observed_on >= lo)
            .filter(dated_by_day(KeywordMentionRead.article_id))  # R101: the series sums what the headline sums
            .group_by(KeywordMentionRead.observed_on)
            .all()
        )
        for d, c in rows:
            key = d.isoformat() if hasattr(d, "isoformat") else str(d)
            agg[key] = agg.get(key, 0) + int(c or 0)
    return [{"date": d, "count": c} for d, c in sorted(agg.items())]


def undated_block(db, keyword_ids, *, days: int, today: date | None = None) -> dict:
    """Row 466 (R853 condition 4): how many of the articles behind a group's sparkline have no date of their own and are
    drawn at the day the app collected them, counted over exactly what :func:`daily_series` sums (the same deduped id
    set, the same ``observed_on >= today - days`` and the same quarantine/screening slice). A set too large for one
    bound-variable list reads "not counted", never a partial count."""
    from sqlalchemy import select

    from src.analytics import undated as u
    from src.analytics.law_slice import dated_by_day
    from src.database.derived_views import KeywordMentionRead

    ids = sorted(keyword_ids)
    if not ids:
        return u.undated_in_ids(db, [], kind=u.KIND_COLLECTION)
    if len(ids) > _IN_CHUNK:
        return u.not_counted_block(u.KIND_COLLECTION)
    lo = (today or date.today()) - timedelta(days=days)
    sel = select(KeywordMentionRead.article_id).where(
        KeywordMentionRead.keyword_id.in_(ids),
        KeywordMentionRead.observed_on >= lo,
        dated_by_day(KeywordMentionRead.article_id),
    )
    return u.undated_in_select(db, sel, kind=u.KIND_COLLECTION)


def undated_blocks(db, id_sets: list[set[int]], *, days: int, today: date | None = None) -> list[dict]:
    """Row 474: :func:`undated_block` for several groups at once, one block per id set and in the same order, with the
    same output. The sparkline groups used to cost two reads each (their undated articles, then those with a feed
    date). Here ONE windowed read counts every group's distinct undated articles, and one more counts how many of them
    carry a feed date, for the groups within :data:`~src.analytics.undated.FEED_COUNT_CAP` only (the feed date is read
    from the article row, as before never past the cap). The groups' ``(group, keyword)`` pairs travel as literal
    integers in a VALUES list (no bound variables, so no bound-list limit), and the per-group deduplication happens in
    SQL, so nothing grows in memory with the corpus. A set past one bound list stays "not counted" and an empty one
    stays 0, as before. When a read fails, every group is counted on its own by :func:`undated_block`, which says "not
    counted" for whatever cannot be read."""
    from sqlalchemy import Integer, column, func, select, values

    from src.analytics import undated as u
    from src.analytics.law_slice import dated_by_day
    from src.database.derived_views import KeywordMentionRead
    from src.database.maintenance import StatementTimeout
    from src.database.models import Article

    pairs = [(g, int(k)) for g, ids in enumerate(id_sets) if ids and len(ids) <= _IN_CHUNK for k in ids]
    counted: dict[int, tuple[int, int]] = {}
    if pairs:
        lo = (today or date.today()) - timedelta(days=days)
        # A CTE, because SQLite has no ``(VALUES ...) AS name (columns)`` alias but does take ``WITH name(columns) AS``.
        groups = (
            values(column("gid", Integer), column("kid", Integer), name="sg_keywords", literal_binds=True)
            .data(pairs)
            .cte("sg_keywords")
        )
        undated = (
            select(groups.c.gid, KeywordMentionRead.article_id)
            .join(KeywordMentionRead, KeywordMentionRead.keyword_id == groups.c.kid)
            .where(
                KeywordMentionRead.observed_on >= lo,
                dated_by_day(KeywordMentionRead.article_id),
                KeywordMentionRead.article_id.in_(u.undated_ids_select()),
            )
            .distinct()
            .subquery()
        )
        # Two statements, never one join for every group: an article's feed date has no index and is read from its
        # row (through the codec), so it is read only for a group whose count is within FEED_COUNT_CAP, as before.
        sizes = select(undated.c.gid, func.count()).group_by(undated.c.gid)
        try:
            n_by_group = {int(g): int(n) for g, n in db.execute(sizes)}
            small = sorted(g for g, n in n_by_group.items() if n <= u.FEED_COUNT_CAP)
            feed_by_group: dict[int, int] = {}
            if small:
                feeds = (
                    select(undated.c.gid, func.count(Article.feed_entry_published_at))
                    .join(Article, Article.id == undated.c.article_id)
                    .where(undated.c.gid.in_(small))
                    .group_by(undated.c.gid)
                )
                feed_by_group = {int(g): int(f) for g, f in db.execute(feeds)}
            counted = {g: (n, feed_by_group.get(g, 0)) for g, n in n_by_group.items()}
        except StatementTimeout:  # the request's deadline is the caller's to handle
            raise
        except Exception as exc:  # noqa: BLE001 - each group on its own, as before, never a partial count
            log_failure(logger, "batched undated count failed; counting each group on its own", exc, level=logging.WARNING)
            return [undated_block(db, ids, days=days, today=today) for ids in id_sets]
    out: list[dict] = []
    for g, ids in enumerate(id_sets):
        if not ids or len(ids) > _IN_CHUNK:
            out.append(undated_block(db, ids, days=days, today=today))
            continue
        n, feed = counted.get(g, (0, 0))
        out.append(u.block_for_counts(u.KIND_COLLECTION, n, feed))
    return out


def series_window(days: int, today: date | None = None) -> dict[str, str]:
    """The ``[start, end]`` a ``days``-long daily series was drawn over.

    PRH-31: a series that omits its zero days is honest about the DATA and lies
    about the AXIS as soon as a renderer places points by INDEX -- day 1 and day 5
    render adjacent, so a reader sees a run where there was a gap. The repair the
    backlog suggested was zero-FILLING; the renderer already carries the opposite
    convention on the same surface ("The line breaks where nothing was recorded --
    a gap is not a zero"), and two conventions for one quantity is how two surfaces
    come to disagree. So the points are left exactly as they are and the WINDOW
    travels beside them, which is what the renderer's shared-time-axis mode needs
    to place each point at its true calendar position.

    It must come from the SERVER, and from the same ``today`` the series used: a
    client that recomputed ``now - days`` would draw a window one day out whenever
    the two clocks straddle midnight or sit in different zones, and would silently
    rescale the axis to the DATA whenever the last observation is older than the
    window -- hiding exactly the quiet tail a rate chart exists to show.
    """
    today = today or date.today()
    return {"start": (today - timedelta(days=days)).isoformat(), "end": today.isoformat()}


def group_rate(
    db,
    keyword_ids,
    *,
    window_days: int = 7,
    baseline_days: int = 30,
    today: date | None = None,
) -> dict:
    """The recent-vs-baseline RATE for a group's distinct id set -- the SAME
    disclosed ratio the corpus-wide ``queries.trending`` grammar uses (never a
    significance test, a transparent ratio): growth = recent / expected, where
    expected = (prior / baseline_days) * window_days. A brand-new group with no
    prior reports growth as the recent count (an honest floor, not a divide-by-
    zero fabrication)."""
    today = today or date.today()
    w_start = today - timedelta(days=window_days)
    b_start = w_start - timedelta(days=baseline_days)
    hi = today + timedelta(days=1)
    recent = _windowed_sum(db, keyword_ids, w_start, hi)
    prior = _windowed_sum(db, keyword_ids, b_start, w_start)
    return _rate_payload(recent, prior, window_days=window_days, baseline_days=baseline_days)


def _rate_payload(recent: int, prior: int, *, window_days: int, baseline_days: int) -> dict:
    """:func:`group_rate`'s payload from the two windowed sums."""
    expected = (prior / baseline_days) * window_days if baseline_days else 0.0
    # Routed through queries._growth_of (2026-08-13) so the sentinel rule has ONE
    # implementation rather than three. This line used to inline it, and inlining is
    # what let the FLAG go missing: a consumer had no way to tell the recent count
    # from a real multiple, and the docstring above called the substitution "an
    # honest floor" -- which is a disclosure standing in for the fact a reader needs.
    from src.analytics.queries import _growth_of

    growth, is_ratio = _growth_of(recent, expected)
    return {
        "recent": int(recent),
        "prior": int(prior),
        "expected": round(expected, 2),
        "growth": round(growth, 2),
        "growth_is_ratio": is_ratio,
        "window_days": window_days,
        "baseline_days": baseline_days,
    }


def rates_and_series(
    db, id_sets: list[set[int]], *, window_days: int, baseline_days: int, today: date | None = None
) -> list[tuple[dict, list[dict]]]:
    """Row 490: :func:`group_rate` and :func:`daily_series` for several groups at once, one ``(rate, series)`` per id
    set and in the same order, with the same output. The sparkline groups used to cost three reads each (the recent
    window, the prior window and the daily series); here ONE read takes the summed mention count per ``(keyword,
    day)`` from the baseline's first day over the union of every group's ids, and each group's three figures are summed
    from its own ids. Every figure is a sum per keyword id, so summing a group's ids from the shared read gives exactly
    what its own read gave. When the opt-in rollup serve answers a window, it is the cheaper source and each group is
    read as before."""
    from sqlalchemy import func

    from src.analytics import rollup_serve
    from src.analytics.law_slice import dated_by_day
    from src.database.derived_views import KeywordMentionRead

    today = today or date.today()
    w_start = today - timedelta(days=window_days)
    b_start = w_start - timedelta(days=baseline_days)
    hi = today + timedelta(days=1)
    every = sorted({i for ids in id_sets for i in ids})
    served = bool(every) and (
        rollup_serve.windowed_counts(db, lo=w_start, hi=today) is not None
        or rollup_serve.windowed_counts(db, lo=b_start, hi=w_start - timedelta(days=1)) is not None
    )
    if served:
        return [
            (
                group_rate(db, ids, window_days=window_days, baseline_days=baseline_days, today=today),
                daily_series(db, ids, days=window_days, today=today),
            )
            for ids in id_sets
        ]
    per_kw: dict[int, list[tuple[date, int]]] = {}
    for chunk in _chunks(every):
        rows = (
            db.query(
                KeywordMentionRead.keyword_id,
                KeywordMentionRead.observed_on,
                func.coalesce(func.sum(KeywordMentionRead.count), 0),
            )
            .filter(KeywordMentionRead.keyword_id.in_(chunk), KeywordMentionRead.observed_on >= b_start)
            .filter(dated_by_day(KeywordMentionRead.article_id))  # R101 / R830, as each group's own reads
            .group_by(KeywordMentionRead.keyword_id, KeywordMentionRead.observed_on)
            .all()
        )
        for kid, day, total in rows:
            per_kw.setdefault(int(kid), []).append((day, int(total or 0)))
    out: list[tuple[dict, list[dict]]] = []
    for ids in id_sets:
        recent = prior = 0
        by_day: dict[str, int] = {}
        for kid in ids:
            for day, total in per_kw.get(kid, ()):
                if w_start <= day < hi:
                    recent += total
                elif b_start <= day < w_start:
                    prior += total
                if day >= w_start:  # the series' own window: from w_start, with no upper bound, as daily_series
                    key = day.isoformat() if hasattr(day, "isoformat") else str(day)
                    by_day[key] = by_day.get(key, 0) + total
        rate = _rate_payload(recent, prior, window_days=window_days, baseline_days=baseline_days)
        out.append((rate, [{"date": d, "count": c} for d, c in sorted(by_day.items())]))
    return out


def supergroup_stats(
    db,
    sg,
    *,
    other_groups: list[tuple[str, list[tuple[str, str | None]]]] | None = None,
    window_days: int = 7,
    baseline_days: int = 30,
    today: date | None = None,
) -> dict:
    """The full honest stat payload for ONE super-group (S1).

    ``sg`` is a ``KeywordSuperGroup`` ORM row (its ``.members`` relationship is
    read). ``other_groups`` is the SAME ``[(name, [(normalized_term, ring_id)])]``
    shape ``cross_group_membership`` takes, over ALL groups (including this one) --
    pass it once per listing call so the O(members^2) overlap scan runs once, not
    once per group.

    Returns ``{group_total: {mentions, distinct_keywords}, dominance: {member,
    mentions, share}, rate: {...}, distinct_sources: n, languages: {...},
    cross_group_overlap: {member_key: [other group names]}, within_group_overlap:
    {member_key: [other member keys]}, method, caveat}``. A group with zero
    resolvable members degrades honestly (zeros, no fabricated dominance)."""
    member_rows = [(m.normalized_term, m.ring_id) for m in sg.members]
    member_id_sets = resolve_member_keyword_ids(db, member_rows)
    all_ids = distinct_ids(member_id_sets)

    per_id_mentions = _per_id_mentions(db, all_ids)
    group_mentions = sum(per_id_mentions.values())

    # Per-MEMBER mentions over ITS OWN (unresolved-for-overlap) id set -- used only
    # for the dominance disclosure, never summed across members for the group total
    # (that is exactly the double-counting bug this module fixes).
    member_mentions = {
        key: sum(per_id_mentions.get(kid, 0) for kid in ids)
        for key, ids in member_id_sets.items()
    }
    dominance = None
    if group_mentions > 0 and member_mentions:
        top_key = max(member_mentions, key=lambda k: member_mentions[k])
        top_val = member_mentions[top_key]
        dominance = {
            "member": top_key,
            "mentions": top_val,
            "share": round(top_val / group_mentions, 4),
        }

    overlap_within = member_overlaps(member_id_sets)
    cross = cross_group_membership(other_groups) if other_groups is not None else {}
    overlap_cross = {
        key: [n for n in cross.get((key, ring_id), []) if n != sg.name]
        for key, ring_id in member_rows
        if (key, ring_id) in cross
    }

    return {
        "group_total": {
            "mentions": group_mentions,
            "distinct_keywords": len(all_ids),
        },
        "dominance": dominance,
        "rate": group_rate(db, all_ids, window_days=window_days, baseline_days=baseline_days, today=today),
        "distinct_sources": _distinct_source_count(db, all_ids),
        "languages": _language_breakdown(db, all_ids, per_id_mentions),
        "cross_group_overlap": overlap_cross,
        "within_group_overlap": {k: v for k, v in overlap_within.items() if v},
        "method": (
            "Members resolved to their DISTINCT (deduped) keyword-id set FIRST — a "
            "keyword covered by two members of the same group (a plain family AND a "
            "covering ring) counts once, never twice. Mentions/sources/languages read "
            "the denormalised keyword_mentions columns only (no content decrypt). "
            "The recent-vs-baseline rate is the same disclosed ratio as trending "
            "keywords, never a significance test."
        ),
        "caveat": (
            "Counts and ratios only, no composite score. A group's headline total "
            "can be dominated by one member (see 'dominance') and a member can "
            "legitimately sit in more than one group (see 'cross_group_overlap') — "
            "both are disclosed, never silently summed as if exclusive."
        ),
    }


REDUNDANT_MEMBER_METHOD = (
    "A plain family member whose ENTIRE resolved keyword-id set is already covered "
    "by a ring member in the same group (structural subset, not a guess) — the "
    "legacy-residue pattern left behind once a covering ring was added on top of an "
    "older plain-family entry (supergroups brief S4.1: the AI group's plain "
    "model/models/ia/données members beside the covering artificial-intelligence "
    "ring). A REPORT only — nothing is removed automatically; the maintainer reviews "
    "each row and removes it (or not) via the existing member-remove action, "
    "honoring user-edit-wins. Never a sweep."
)


def find_redundant_family_members(db) -> list[dict]:
    """Plain family members that are fully redundant with a ring ALREADY in the
    same group (S4.1) — a diagnostic REPORT, never an auto-applied fix.

    Returns ``[{"sg_id", "sg_name", "member", "redundant_with_rings"}]``, one row
    per plain member whose resolved keyword-id set is a non-empty subset of the
    union of the group's own ring members' ids. A member covering NO keyword (an
    unresolved/dead entry) is never flagged here — that is a config-lint concern,
    not a redundancy one."""
    from src.database.models import KeywordSuperGroup

    out: list[dict] = []
    sgs = db.query(KeywordSuperGroup).order_by(KeywordSuperGroup.name).all()
    for sg in sgs:
        member_rows = [(m.normalized_term, m.ring_id) for m in sg.members]
        ring_keys = [k for k, rid in member_rows if rid]
        if not ring_keys:
            continue  # no ring in this group -> nothing can be "covered by a ring"
        id_sets = resolve_member_keyword_ids(db, member_rows)
        ring_union: set[int] = set()
        for key in ring_keys:
            ring_union |= id_sets.get(key, set())
        if not ring_union:
            continue
        for norm, ring_id in member_rows:
            if ring_id:
                continue  # only plain family members are candidates
            own_ids = id_sets.get(norm, set())
            if own_ids and own_ids <= ring_union:
                out.append(
                    {
                        "sg_id": sg.id,
                        "sg_name": sg.name,
                        "member": norm,
                        "redundant_with_rings": [
                            k for k in ring_keys if id_sets.get(k, set()) & own_ids
                        ],
                    }
                )
    return out
