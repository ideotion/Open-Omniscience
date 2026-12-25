"""
Read-side analytics over the keyword-mention store.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Every figure here is a real aggregate over the keyword mentions (read through
``KeywordMentionRead``, R96) — counts, a defined
growth ratio for "trending", and PMI for associations — with sample sizes and an
explicit method/caveat. Nothing is invented. Context snippets are sliced from the
stored article text around the recorded first-occurrence offset.
"""

from __future__ import annotations

import contextlib
import heapq
import itertools
import logging
import math
import os
import time
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.selectable import Join

from src.analytics import pmi_total
from src.analytics.quarantine_scope import (
    deleting_ids_select,
    not_counted,
    pending_ids_select,
    pending_keyword_contributions,
)
from src.analytics.source_article_counts import unquarantined_counts_by_source
from src.database.country_form import CountryCode
from src.database.derived_views import KeywordMentionRead
from src.database.models import (
    Article,
    ArticleEntity,
    ArticleMentionedDate,
    ArticleMentionedPlace,
    Keyword,
    KeywordFamilyOverride,
    ScreeningPending,
    Source,
)
from src.database.outlet import FEEDS_NOT_OUTLETS
from src.database.stand_in import not_a_stand_in_article_id
from src.shared_text import said

if TYPE_CHECKING:
    from src.analytics.window_pass import Tallies

_LOG = logging.getLogger(__name__)

# Chunk size for id IN(...) queries -- stay under SQLite's historical ~999
# bound-variable ceiling, the same repo-wide invariant as latest.py:_SQL_IN_CHUNK
# and the per-module *_IN_CHUNK helpers (corroboration.py/story_propagation.py/
# convergence.py/disputed_chronology.py/source_quality.py) and this module's own
# GRAPH_ARTICLE_CAP. Used where a derived id list (e.g. distinct co-occurring
# keyword ids) has no independent bound of its own (audit finding 2026-07-17).
_IN_CHUNK = 900


def _chunked(ids: list[int], size: int = _IN_CHUNK):
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


def kind_from(is_entity, entity_type) -> str:
    """The kind of a keyword from its two stored columns. ``kind_of`` and the rollup's streamed
    keyword projection (no ORM entity, so no ``Keyword`` to hand ``kind_of``) share this ONE rule."""
    if not is_entity:
        return "term"
    return entity_type or "entity"


def kind_of(kw: Keyword) -> str:
    return kind_from(kw.is_entity, kw.entity_type)


def _normalize(term: str) -> str:
    return " ".join(term.split()).casefold()


def load_overrides(session) -> dict[str, dict]:
    """User family overrides as ``{normalized: {family_key, label, kind}}`` (authoritative)."""
    return {
        o.normalized_term: {"family_key": o.family_key, "label": o.canonical_label, "kind": o.kind}
        for o in session.query(KeywordFamilyOverride).all()
    }


def _ring_lang_of(session, stored: dict[str, str | None]):
    """Build ``lang_of(normalized) -> effective language`` for cross-language rings.

    Effective language = the stored ``Keyword.language`` when known, else the
    dominant article-language of that keyword's mentions (a signature-supported
    join — so an en-dominant "main" stays out of the fr ``hand`` ring). Only ring
    members are resolved, and the signature query runs only for the unknown-
    language ones, so the overhead is bounded to a handful of terms.
    """
    from src.analytics import equivalence

    cand = {n for n in stored if equivalence.is_ring_term(n)}
    eff: dict[str, str | None] = {n: stored.get(n) for n in cand}
    need_sig = [n for n in cand if not eff.get(n)]
    if need_sig:
        rows = (
            session.query(
                Keyword.normalized_term,
                Article.language,
                func.count(func.distinct(KeywordMentionRead.article_id)),
            )
            .join(KeywordMentionRead, KeywordMentionRead.keyword_id == Keyword.id)
            .join(Article, Article.id == KeywordMentionRead.article_id)
            .filter(Keyword.normalized_term.in_(need_sig))
            .group_by(Keyword.normalized_term, Article.language)
            .all()
        )
        sig: dict[str, dict[str, int]] = {}
        for norm, lang, c in rows:
            sig.setdefault(norm, {})[lang or "?"] = int(c)
        for n in need_sig:
            s = sig.get(n)
            eff[n] = max(s, key=lambda k: s[k]) if s else None
    return lambda norm: eff.get(norm)


_RING_CAVEAT = (
    "Cross-language equivalents merged into one concept; per-language counts shown "
    "(language_breakdown); the user can split any ring."
)

# Languages without word-segmentation: keyword extraction is whitespace-based and does
# NOT segment these, so keyword analytics over articles in them are incomplete. The
# diagnostics engine_report flags the same set; this surfaces it to the user, by ruling
# (audit-07 B1 disclosure sweep: the app ships zh/ja locales, so the honesty gap must be
# stated where the user actually reads keywords, not only in a diagnostics export).
_UNSEGMENTED_LANGS = frozenset({"zh", "ja"})


def unsegmented_note(session, article_ids: list[int], files=None) -> dict | None:
    """An honest disclosure when the matched set contains unsegmented-language articles.

    Returns ``{languages, n_articles, note}`` when any article in the set is in a
    language the keyword extractor cannot segment (zh/ja), else ``None``. One cheap
    indexed COUNT grouped by language — no extraction, no score. Surfaced so a user
    looking at sparse/empty keyword analytics for a Chinese/Japanese corpus learns WHY
    instead of mistaking it for "no keywords".
    """
    if not article_ids:
        return None
    if files is not None and files.spans_segments(article_ids):
        from src.analytics import corpus_files

        _src, by_lang = corpus_files.source_language_counts(session, files, files.readable(article_ids))
        rows = [(lang, n) for lang, n in by_lang.items() if (lang or "").lower() in _UNSEGMENTED_LANGS]
    else:
        rows = (
            session.query(Article.language, func.count(Article.id))
            .filter(Article.id.in_(article_ids))
            .filter(func.lower(Article.language).in_(sorted(_UNSEGMENTED_LANGS)))
            .group_by(Article.language)
            .all()
        )
    if not rows:
        return None
    langs = sorted({(lang or "").lower() for lang, _ in rows})
    n = int(sum(c for _, c in rows))
    return {
        "languages": langs,
        "n_articles": n,
        "note": (
            f"Keyword extraction does not segment {', '.join(langs)} (no word "
            f"boundaries), so keyword analytics for {n} article(s) in those languages "
            "are incomplete — this is a known limit, not an empty result."
        ),
    }


def _resolve_by_lemma(session, norm: str) -> Keyword | None:
    """The second EXACT try: the typed term's lemma (Q416 = a, 2026-09-17).

    THE PROBLEM THIS SOLVES, which is not search expansion. Lemmatisation now happens at
    EXTRACTION, so the corpus stores `sanction` where the articles said "sanctions" -- and
    a reader who types the word the articles actually used would get nothing back, because
    the two sides of the comparison stopped agreeing about the key. The recorded rule is
    to normalise on BOTH sides; this is that, one function later. It is emphatically NOT
    ring expansion (`S04-07`): it never widens a query to another TERM, only to the same
    word's own stored form.

    STILL EXACT, so ``exact=True`` keeps meaning what it says. The typed term carries no
    language, so the lemma is computed under each language the app lemmatises -- a handful
    of candidates, usually collapsing to one or two distinct strings -- and matched by
    EQUALITY, never by ``LIKE``. Where the candidates reach SEVERAL different keywords the
    answer is genuinely ambiguous (two languages' words sharing one lemma), and this
    returns None rather than ranking them by mention count: that ranking is precisely the
    recorded homograph defect that made "Dy" resolve to "already".

    THE CHAIN IS FOLLOWED, as the fold follows it (M1, the 2026-09-27 re-walk). The fold
    keys a word by :func:`src.analytics.extract.lemma_key`, which walks the lemmatiser to
    a fixed point: fr ``nouvelles`` -> ``nouvelle`` -> ``nouveau``. One step here reached
    only ``nouvelle``, itself a row the fold had emptied, so the chip counting 109 still
    opened "0 mentions". Every form a chain passes through is a candidate, at its hop
    distance. A row nothing points at any more is not a meaning the corpus holds, so where
    several rows are reached the ones with mentions are preferred, and among those the
    NEAREST hop: one live row there is the answer, two are the ambiguity refused above.
    """
    from src.analytics.extract import _LEMMA_CHAIN_MAX
    from src.analytics.lemma import LEMMA_LANGS, lemmatize

    hop: dict[str, int] = {}
    for lg in LEMMA_LANGS:
        key, seen = norm, {norm}
        for step in range(1, _LEMMA_CHAIN_MAX + 1):
            lem = lemmatize(key, lg)
            if not lem or lem in seen:
                break
            seen.add(lem)
            hop[lem] = min(hop.get(lem, step), step)
            key = lem
    if not hop:
        return None
    rows = session.query(Keyword).filter(Keyword.normalized_term.in_(sorted(hop))).all()
    if len(rows) <= 1:
        return rows[0] if rows else None
    pool = [r for r in rows if _has_mentions(session, int(r.id))] or rows
    nearest = min(hop[r.normalized_term] for r in pool)
    at = [r for r in pool if hop[r.normalized_term] == nearest]
    return at[0] if len(at) == 1 else None


def _has_mentions(session, keyword_id: int) -> bool:
    """Whether any mention row still points at this keyword -- the same authoritative
    test ``prune_orphan_keywords`` uses, one ``(keyword_id, article_id)`` index seek."""
    return (
        session.query(KeywordMentionRead.id)
        .filter(KeywordMentionRead.keyword_id == keyword_id)
        .first()
        is not None
    )


def _prefer_surviving(session, norm: str, kw: Keyword) -> Keyword:
    """An exact hit that the FOLD EMPTIED gives way to the keyword its mentions went to.

    The fold job (:mod:`src.analytics.keyword_fold`) moves ``nouvelle``'s mentions to the
    ``nouveau`` key and leaves the emptied ``nouvelle`` row for the regular prune, by
    design (``OPEN_QUEUE.md``: "LEFT OUT: deleting the keywords a fold empties"). Every
    keyword surface still passes the DISPLAY term, which is the inflected surface, so
    until the prune runs the exact match lands on the husk and reports "0 mentions in 0
    articles" beside a chip counting 109. This is the read side only: nothing the fold
    writes changes. The lemma rung is the same EXACT, ambiguity-refusing try
    :func:`_resolve_by_lemma` already is, and the emptied row stays the answer when that
    finds nothing with mentions -- a keyword with no mentions is still the honest answer
    to a term nothing else carries.
    """
    if _has_mentions(session, int(kw.id)):
        return kw
    alt = _resolve_by_lemma(session, norm)
    if alt is not None and int(alt.id) != int(kw.id) and _has_mentions(session, int(alt.id)):
        return alt
    return kw


def resolve_keyword(session, term: str, *, exact: bool = False) -> Keyword | None:
    """Map a user term to a stored keyword: exact normalized match, else (unless
    ``exact=True``) the best fuzzy ``LIKE %term%`` match by mention count.

    ``exact=True`` disables the fuzzy fallback entirely -- audit §4.1 (P0, 2026-09-08):
    a caller that turns the resolved keyword into a LABEL on a display surface (a chart
    title, a "Resolved to X" line, a hover-stats line) must never let an arbitrary
    substring match stand in for "not found" -- the same homograph vector already fixed
    for supply-chain ripple's commodity lookup (:func:`src.analytics.supply_chain_ripple.
    _exact_keyword_id`): a short/rare probe term (a commodity symbol like "Dy", "Nd",
    "Pr") can be a substring of a wholly unrelated, high-mention-count keyword ("already",
    "indiqué", "proposed"), and the fuzzy fallback confidently returns that keyword,
    ranked by mention count, as if it were the answer to the query. Every DISPLAY caller
    in this module that renders the resolved term as a chart/graph/hover LABEL now passes
    ``exact=True`` (``trend``, ``trend_range_article_ids``, ``associations``,
    ``keyword_stats``, ``context``) so a term that does not resolve exactly returns the
    honest empty result instead of the nearest match.

    WHERE THE FUZZY DEFAULT SURVIVES, and why -- corrected 2026-09-09, because the
    first version of this paragraph named ``link_analysis.py`` and ``producers.py``
    as callers that legitimately stay fuzzy, and BOTH turned out to carry the same
    defect. A docstring that describes another module's behaviour is a claim with a
    shelf life, so this one now says only what was checked:

    * ``src/briefing/producers.py``'s ``price_narrative`` -- FIXED to ``exact=True``.
      It did not merely label a chart: it ran a significance test on the
      mis-resolved keyword and published the result to Home as a Lead.
    * ``src/api/link_analysis.py``'s ``/api/links/shared`` -- FIXED to ``exact=True``.
      Its ``term`` was ``_corpusTerm`` (the corpus window, deleted in #2317), never typed.
    * ``producers.py``'s five OTHER call sites resolve ``term["term"]`` straight out
      of ``q.trending()`` -- already a stored keyword, so the exact match always hits
      and the fallback is unreachable. Left as-is deliberately.

    So the permissive default currently has no caller relying on it. Keep it for a
    genuine human-typed, forgiving search box; reach for ``exact=True`` for anything
    that turns the answer into a label, a count, or a statistic.
    """
    norm = _normalize(term)
    if not norm:
        return None
    kw = session.query(Keyword).filter_by(normalized_term=norm).first()
    if kw:
        return _prefer_surviving(session, norm, kw)
    kw = _resolve_by_lemma(session, norm)
    if kw:
        return kw
    if exact:
        return None
    rows = (
        session.query(Keyword, func.coalesce(func.sum(KeywordMentionRead.count), 0).label("m"))
        .outerjoin(KeywordMentionRead, KeywordMentionRead.keyword_id == Keyword.id)
        .filter(Keyword.normalized_term.like(f"%{norm}%"))
        .group_by(Keyword.id)
        .order_by(func.coalesce(func.sum(KeywordMentionRead.count), 0).desc())
        .limit(1)
        .all()
    )
    return rows[0][0] if rows else None


# --------------------------------------------------------------------------- #
# Cross-language CONCEPT resolution (Q501, Q417) — the keyword-keyed half
# --------------------------------------------------------------------------- #


def keyword_frequency(session) -> Callable[[Sequence[str]], dict[str, int]]:
    """The injected corpus-frequency resolver Q503's "most frequent first" needs.

    ``equivalence.py`` is pure by design (no DB), so the ordering that decides WHICH
    forms survive the fan-out cap is injected rather than imported — the same discipline
    as ``merge_equivalents``'s ``lang_of``.

    A form the corpus has never indexed is OMITTED from the answer, never returned as
    ``0``: an unmeasured form and a form measured at zero mentions are different facts,
    and the expander sorts the two differently on purpose (an unmeasured form keeps its
    ring position instead of being pushed behind forms it may genuinely outrank).
    """

    def _freq(terms: Sequence[str]) -> dict[str, int]:
        wanted = [t for t in {str(x or "").strip().casefold() for x in terms} if t]
        out: dict[str, int] = {}
        for i in range(0, len(wanted), _IN_CHUNK):
            chunk = wanted[i : i + _IN_CHUNK]
            rows = (
                session.query(
                    Keyword.normalized_term,
                    func.coalesce(func.sum(KeywordMentionRead.count), 0),
                )
                # R831: the slice is in the join's ON, so a form whose only mentions are left out still reads as 0, never
                # as unmeasured.
                .outerjoin(
                    KeywordMentionRead,
                    (KeywordMentionRead.keyword_id == Keyword.id) & not_counted(KeywordMentionRead.article_id),
                )
                .filter(Keyword.normalized_term.in_(chunk))
                .group_by(Keyword.normalized_term)
                .all()
            )
            for term, n in rows:
                out[str(term)] = int(n or 0)
        return out

    return _freq


class ConceptKeywords:
    """The stored keywords ONE resolved concept covers — Q501's keyword-keyed half.

    Q501 asks for ``resolve_concept(term, ui_lang, sense)`` computed once and passed to
    BOTH the FTS path and the keyword-keyed aggregates. ``ConceptResolution`` is the FTS
    half (it IS the ``ExpandTerms`` hook); this is the other half — the ring's forms
    looked up in the ``keywords`` table so ``trend`` / ``associations`` / ``keyword_stats``
    / ``context`` can aggregate over the concept rather than over one spelling of it.

    EXACT, ALWAYS. Every form is matched on ``normalized_term`` equality. The fuzzy
    ``LIKE %term%`` fallback in :func:`resolve_keyword` never runs here, because this is
    a display surface and audit §4.1's P0 (a commodity ``Dy`` resolving to the English
    word "already") is exactly what a fuzzy match on a ring member would reproduce, once
    per language.

    THE LANGUAGE BREAKDOWN COMES FROM THE RING, NOT FROM ``Keyword.language``. The ring
    file states ``lang:term`` from Wikidata — a finding. ``Keyword.language`` is
    first-write-wins and the repo's own ``reconcile_keyword_language`` is the documented
    repair for it — a hint. Where they disagree the ring is the one that can be checked,
    so it is the one published, and ``method`` says so.
    """

    __slots__ = ("concept", "keywords", "primary", "by_language", "missing")

    def __init__(self, *, concept, keywords, primary, by_language, missing) -> None:
        self.concept = concept
        self.keywords = tuple(keywords)
        self.primary = primary
        self.by_language = dict(by_language)
        self.missing = tuple(missing)

    @property
    def ids(self) -> list[int]:
        return [int(k.id) for k in self.keywords]

    @property
    def is_ring(self) -> bool:
        """True when the SEARCH widened past the typed form AND the corpus has more than one."""
        return self.concept.expanded and len(self.keywords) > 1

    def language_ids(self) -> dict[str, list[int]]:
        return {lang: list(v) for lang, v in self.by_language.items()}


def _ring_language_map(concept) -> dict[str, list[str]]:
    """``{ring language: [its forms, among the ones actually searched]}``.

    A form the ring files under SEVERAL languages appears under each of them, because
    that is what the ring says and collapsing it onto one would be a silent pick. The
    consequence is stated wherever the breakdown is published: the per-language figures
    can overlap, so they do not sum to the distinct total.
    """
    applied = concept.expansion.applied
    if applied is None:
        return {}
    searched = {str(t).casefold() for t in concept.literals}
    searched.add(concept.normalized)
    out: dict[str, list[str]] = {}
    for lang, term in applied.members:
        if term not in searched:
            continue
        bucket = out.setdefault(lang, [])
        if term not in bucket:
            bucket.append(term)
    return out


def resolve_concept_keywords(
    session,
    term: str,
    *,
    ui_lang: str | None = None,
    sense: Any = None,
    expand: bool = True,
    cap: Any = -1,
) -> ConceptKeywords:
    """Resolve ``term`` to its concept AND to the stored keywords that concept covers.

    ``cap`` defaults to the sentinel ``-1`` meaning "the ruled default" — passing
    ``None`` is the reader turning the cap OFF, and the two must not be spelled the same
    way. ``expand=False`` is the literal toggle: the result then carries exactly the one
    keyword the typed term resolves to, and every aggregate built on it is
    byte-identical to the pre-ring behaviour.
    """
    from src.analytics.equivalence import CONCEPT_LITERAL_CAP, resolve_concept

    effective_cap = CONCEPT_LITERAL_CAP if cap == -1 else cap
    concept = resolve_concept(
        term,
        ui_lang=ui_lang,
        sense=sense,
        expand=expand,
        cap=effective_cap,
        frequency=keyword_frequency(session) if expand else None,
    )
    wanted: list[str] = []
    for lit in concept.literals:
        n = _normalize(lit)
        if n and n not in wanted:
            wanted.append(n)
    found: dict[str, Any] = {}
    for i in range(0, len(wanted), _IN_CHUNK):
        chunk = wanted[i : i + _IN_CHUNK]
        for kw in session.query(Keyword).filter(Keyword.normalized_term.in_(chunk)).all():
            found.setdefault(str(kw.normalized_term), kw)
    # A form whose own row the fold EMPTIED resolves to the keyword its mentions went to,
    # exactly as ``resolve_keyword`` does (``_prefer_surviving``), so a ring form never
    # counts the husk and misses the keyword that carries its mentions.
    for n in list(found):
        found[n] = _prefer_surviving(session, n, found[n])
    # THE LEMMA RUNG, and why it belongs here (found by reading this against S04-06 after
    # it merged, not by a test). Extraction lemmatises, so the corpus stores `sanction`
    # where the articles said "sanctions" -- and a RING member is a surface form from
    # Wikidata, not a lemma. Without this pass, every ring form whose stored keyword sits
    # under its lemma is simply absent from the concept, and the aggregate silently
    # under-reports the concept in exactly the languages the lemmatiser covers.
    # ``_resolve_by_lemma`` is the same EXACT second try ``resolve_keyword`` uses: equality
    # against the lemma candidates, never ``LIKE``, and ``None`` when several distinct
    # keywords answer -- so the recorded homograph defect cannot re-enter through a ring.
    for n in wanted:
        if n in found:
            continue
        kw = _resolve_by_lemma(session, n)
        if kw is not None:
            found.setdefault(str(kw.normalized_term), kw)
            found.setdefault(n, kw)
    primary = found.get(_normalize(term))
    # Deterministic order: the typed form first, then the rest in the order the cap kept
    # them (most frequent first when the frequency resolver answered), so a reader
    # comparing two runs over one corpus sees the same list.
    # Deduped by keyword ID, not by the form that reached it: the lemma rung above can
    # map two ring forms onto ONE stored keyword (`sanction` and `sanctions`), and a
    # duplicate id would double every mention that keyword carries in every aggregate
    # built on this list.
    ordered = []
    seen_ids: set[int] = set()
    for n in wanted:
        kw = found.get(n)
        if kw is None or int(kw.id) in seen_ids:
            continue
        seen_ids.add(int(kw.id))
        ordered.append(kw)
    lang_terms = _ring_language_map(concept)
    by_language = {
        lang: list(dict.fromkeys(int(found[t].id) for t in terms if t in found))
        for lang, terms in lang_terms.items()
    }
    by_language = {k: v for k, v in by_language.items() if v}
    missing = tuple(n for n in wanted if n not in found)
    return ConceptKeywords(
        concept=concept,
        keywords=ordered,
        primary=primary,
        by_language=by_language,
        missing=missing,
    )


def concept_arms(
    session,
    ck: ConceptKeywords,
    *,
    assoc_limit: int = 8,
    min_cooccur: int = 2,
    article_cap: int = 4000,
) -> dict:
    """Q512 — the concept as a TREE: the ring at the centre, one arm per LANGUAGE.

    *"The ring is the centre node; each language is an arm; associations hang off the
    arms."* The mind-map rules then say how it may be drawn — centre → arms → always
    outward, deterministic, no cross-tangle, never interpolate structure that is not
    there — and that is a constraint on this function as much as on the renderer,
    because a renderer cannot draw a tree from data that is not one.

    So this returns a genuine two-level tree and refuses everything else:

    **AN ARM IS A LANGUAGE THE CORPUS ACTUALLY CARRIES.** A ring language with no stored
    keyword gets NO arm — an empty arm is a drawn claim that the concept exists there and
    is simply quiet, which is a different fact from "this corpus has nothing in it". Those
    languages are NAMED in ``not_observed`` instead, so the picture still accounts for
    every population it omits rather than silently cropping to what it has.

    **AN ASSOCIATION HANGS OFF THE ARM IT WAS MEASURED ON.** Each arm's associations are
    counted over that language's OWN articles, so a word that only ever co-occurs in
    French appears on the French arm and nowhere else. The concept's own forms are
    excluded, because a ring member co-occurring with its own ring is the structure, not
    a finding.

    **THE ARMS OVERLAP AND THE CENTRE DOES NOT.** An article carrying two languages'
    forms is counted on both arms and once at the centre, so the arms do not add up.
    Stated in the caveat, never left to the reader.

    **ORDERING IS DETERMINISTIC** — arms by article count descending, ties alphabetical;
    associations the same. Two runs over one corpus must produce the same picture, or
    CHANGE stops being signal.

    ``article_cap`` bounds one arm's article set before the co-occurrence scan and says so
    in ``bounded`` when it bit; it never bounds ``articles``, which stays the exact count.
    """
    lang_ids = ck.language_ids()
    ring_langs = _ring_language_map(ck.concept)
    own = {int(i) for i in ck.ids}
    is_hidden = _hidden_predicate()
    arms: list[dict] = []
    for lang, ids in lang_ids.items():
        kw_ids = [int(i) for i in ids]
        if not kw_ids:
            continue
        art_ids: list[int] = []
        for i in range(0, len(kw_ids), _IN_CHUNK):
            rows = (
                session.query(KeywordMentionRead.article_id)
                # the mentions kept for a lost article: a stand-in is no article of this language, and one real article beside it would pass ``min_cooccur``
                .filter(KeywordMentionRead.keyword_id.in_(kw_ids[i : i + _IN_CHUNK]), not_a_stand_in_article_id(KeywordMentionRead.article_id))
                .distinct()
                .all()
            )
            art_ids.extend(int(r[0]) for r in rows)
        art_ids = sorted(set(art_ids))
        n_articles = len(art_ids)
        if not n_articles:
            continue
        # A DETERMINISTIC bound, not a sample: the oldest ids first is an arbitrary but
        # stable rule, so a re-run draws the same arm.
        scan = art_ids[:article_cap]
        counts: dict[int, int] = {}
        for i in range(0, len(scan), _IN_CHUNK):
            rows = (
                session.query(KeywordMentionRead.keyword_id, func.count(func.distinct(KeywordMentionRead.article_id)))
                .filter(KeywordMentionRead.article_id.in_(scan[i : i + _IN_CHUNK]))
                .group_by(KeywordMentionRead.keyword_id)
                .all()
            )
            for kid, n in rows:
                kid = int(kid)
                if kid in own:
                    continue
                counts[kid] = counts.get(kid, 0) + int(n)
        top = [(k, v) for k, v in counts.items() if v >= min_cooccur]
        top.sort(key=lambda kv: (-kv[1], kv[0]))  # ties by id: the cut is the same on every engine
        # A word the filters hide (the stoplist, a user exclusion, too short, numeric: R111 step T2)
        # is dropped BEFORE the cut, so it never uses one of the slots a shown word could take.
        want = max(0, assoc_limit) * 2
        labels: dict[int, str] = {}
        kept: list[tuple[int, int]] = []
        for i in range(0, len(top), _IN_CHUNK):
            if len(kept) >= want:
                break
            chunk = top[i : i + _IN_CHUNK]
            names = {
                kid: term
                for kid, term, norm in session.query(Keyword.id, Keyword.term, Keyword.normalized_term).filter(
                    Keyword.id.in_([k for k, _ in chunk])
                )
                if not is_hidden(norm)
            }
            for k, v in chunk:
                if k in names and len(kept) < want:
                    kept.append((k, v))
                    labels[k] = names[k]
        top = kept
        # Ranked as TYPED PAIRS and only then rendered: sorting the payload dicts means
        # sorting on `object`, and an unlabelled keyword would otherwise sort by its id.
        ranked = [(str(labels[k]), v) for k, v in top if labels.get(k)]
        ranked.sort(key=lambda r: (-r[1], r[0]))
        assoc = [{"term": t, "articles": int(v)} for t, v in ranked[:assoc_limit]]
        arms.append({
            "language": lang,
            "forms": [str(t) for t in ring_langs.get(lang, [])],
            "articles": n_articles,
            "bounded": n_articles > len(scan),
            "associations": assoc,
        })
    arms.sort(key=lambda a: (-a["articles"], a["language"]))
    # A FORM SHARED BY SEVERAL LANGUAGES IS ONE WORD, AND THE PICTURE HAS TO SAY SO.
    # Found by reading real output: `clima` is the ring's form for es, it AND pt, so one
    # Spanish article produced three arms of one article each -- three arms that look
    # like coverage in three languages and are the same row counted three times. The
    # count is not wrong (the arm is a language of the RING, and its form genuinely
    # matches), but drawn without this it asserts Italian and Portuguese coverage this
    # corpus does not have. Naming the sharing is the honest fix; dropping the arms would
    # hide a ring statement, and merging them would invent a language that is not one.
    by_form: dict[tuple[str, ...], list[str]] = {}
    for a in arms:
        by_form.setdefault(tuple(sorted(a["forms"])), []).append(str(a["language"]))
    for a in arms:
        others = [
            lg for lg in by_form.get(tuple(sorted(a["forms"])), [])
            if lg != a["language"]
        ]
        if others:
            a["form_shared_with"] = sorted(others)
    present = {a["language"] for a in arms}
    not_observed = [
        {"language": lang, "forms": [str(t) for t in terms]}
        for lang, terms in sorted(ring_langs.items())
        if lang not in present
    ]
    applied = ck.concept.expansion.applied
    return {
        "center": {
            "ring_id": applied.ring_id if applied else None,
            "label": (applied.label if applied else None) or ck.concept.term,
            "articles": _distinct_articles(session, ck.ids),
        },
        "arms": arms,
        "not_observed": not_observed,
        "method": (
            "one arm per language the corpus has indexed a form of the concept in; each "
            "arm's associations are co-occurrence counts over THAT language's own "
            "articles, with the concept's own forms excluded"
        ),
        "caveat": (
            "The arms overlap: an article carrying two languages' forms of the concept is "
            "counted on both arms and once at the centre, so the arms do not add up to "
            "it. Where several languages share one spelling the arms carry the same "
            "articles and say so. Counts only, never a score."
        ),
    }


def concept_block(ck: ConceptKeywords) -> dict | None:
    """The payload block every concept-aware aggregate publishes, or ``None``.

    ``None`` whenever the search did not widen — an ordinary single-language query
    carries no extra weight and no extra sentence.

    ANTI-CAPPING: ``total_forms`` counts every form the ring offers and is never the
    cap; ``searched_forms`` says how many were actually looked for; ``forms_absent``
    names how many forms the corpus has not indexed, so a small per-language figure
    reads as "this corpus has little in that language" rather than as a defect.
    """
    if not ck.is_ring:
        return None
    applied = ck.concept.expansion.applied
    out: dict[str, Any] = {
        "ring_id": applied.ring_id if applied else None,
        "concept": applied.label if applied else None,
        "matched_language": applied.language if applied else None,
        "searched_forms": ck.concept.searched_forms,
        "total_forms": ck.concept.total_forms,
        "capped": ck.concept.cap_applied,
        "ordering": ck.concept.ordering,
        "keywords_found": len(ck.keywords),
        "forms_absent": len(ck.missing),
        "method": (
            "aggregated over every form of the concept this corpus has indexed, resolved "
            "through the hand-vetted Wikidata rings by EXACT term match; the language of "
            "each form is the ring's own (a Wikidata statement), not the stored "
            "Keyword.language (first-write-wins)"
        ),
        "caveat": (
            "Per-language figures can overlap: one article mentioning two forms of the "
            "concept is counted under both languages, so they do not add up to the total."
        ),
    }
    if ck.concept.cap_applied:
        out["omitted_forms"] = ck.concept.total_forms - ck.concept.searched_forms
    return out


def _hidden_predicate():

    """Build is_hidden(normalized) from the keyword-filter settings.

    Hides built-in stopwords + user exclusions + too-short / numeric terms, so
    "dumb" keywords never appear in listings (even for already-stored mentions).
    """
    from src.analytics.filters import hidden_set, load_settings

    fs = load_settings()
    hidden = hidden_set()
    min_len, drop_numeric = fs.min_length, fs.drop_numeric

    def is_hidden(norm: str | None) -> bool:
        if not norm:
            return True
        if norm in hidden or len(norm) < min_len:
            return True
        return bool(drop_numeric and norm.replace(" ", "").isdigit())

    return is_hidden


def _apply_kind(query, kind: str | None):
    if not kind:
        return query
    if kind == "term":
        return query.filter(Keyword.is_entity.is_(False))
    if kind in ("entity", "non_term"):
        # "non_term" (the Families "all" view, 2026-07-18 field fix) is the explicit
        # every-non-term-kind aggregation: it filters BEFORE the limit, so it never
        # falls back to a filter-after-limit trim that a term-dominated corpus would
        # starve down to a handful of stray entities. Currently identical to "entity"
        # (entity_type is only ever None/"entity" until a real NER/gazetteer pass
        # populates person/org/location -- out of scope here) -- this is an honest
        # consequence of today's taxonomy, not a bug to paper over.
        return query.filter(Keyword.is_entity.is_(True))
    return query.filter(Keyword.entity_type == kind)


def _tentative_for(session, terms, target_lang):
    """The TENTATIVE rung's rows for a page of keyword rows, or ``{}``.

    Read HERE rather than inside :func:`_annotate_translations` because the ladder is
    pure and this function owns the session. Bounded by the page the caller already
    limited, so it never widens a query that was capped for a reason. Any failure
    degrades to "no tentative rows" -- the ladder then reports ``untranslated``, which is
    the honest answer for a reader who cannot be shown one, and is never worth failing a
    whole keyword page over.
    """
    tl = (target_lang or "").strip().casefold()
    if not tl or session is None or not terms:
        return {}
    try:
        from src.analytics.translation_store import tentative_translations

        return tentative_translations(
            session, [r.get("normalized") or "" for r in terms], tl
        )
    except Exception:  # noqa: BLE001 - a missing table on a pre-migration store, etc.
        return {}


def _annotate_translations(terms, target_lang, stored_lang=None, tentative=None):
    """Make the keyword rows LANGUAGE-AWARE: walk the three-tier ladder for each row and
    stamp WHICH RUNG answered, so every keyword surface can render Q401's label grammar
    from one payload instead of re-deriving it eleven times.

    Each row gains ``translation_tier`` (verified / tentative / untranslated /
    same_language), ``translation_source_lang`` (what Q402's "translated from X" names),
    and, where the ladder refused, ``translation_declined`` + ``senses`` for Q412's
    picker. ``translation`` + ``translation_source`` keep their pre-2026-09-17 meaning
    exactly, so a surface that reads only those two is unchanged -- which is what lets
    the silent surfaces be converted one at a time.

    ``tentative`` is ``{normalized: {text, model, prompt_version}}``, the caller's read
    of ``keyword_translations`` (Q404's table, whose writers are this slice's). It is
    passed IN rather than read here because the ladder itself is pure and this function
    runs inside paths that already own their session.

    Grouped ring rows resolve directly by ``ring_id``; solo rows resolve by
    (effective language, normalized). No-op when ``target_lang`` is empty."""
    tl = (target_lang or "").strip().casefold()
    if not tl:
        return terms
    from src.analytics import equivalence

    stored_lang = stored_lang or {}
    tentative = tentative or {}
    for r in terms:
        norm = r.get("normalized") or ""
        rid = r.get("ring_id")
        # A merged RING row has no single source language -- it is the concept, counted
        # across every language it appears in -- so the ladder is asked by ring id and the
        # "translated from" tag is left off rather than fabricating one of its members as
        # THE source. The per-language breakdown already rides the row for the hover.
        lang = None if rid else (r.get("language") or stored_lang.get(norm))
        res = equivalence.resolve_translation(
            lang, norm, tl, ring_id=rid, tentative=tentative.get(norm)
        )
        payload = res.to_dict()
        # Never overwrite the row's own `ring_id` with the ladder's copy of it, and never
        # let a self-identical answer through (a translation equal to the term adds
        # nothing and would print a "translated from" tag over an unchanged word).
        payload.pop("ring_id", None)
        text = payload.get("translation")
        if text and text.casefold() in {norm.casefold(), (r.get("term") or "").casefold()}:
            payload.pop("translation", None)
            payload.pop("translation_source", None)
            payload["translation_tier"] = equivalence.TIER_UNTRANSLATED
        r.update(payload)
    return terms


def annotate_label_languages(
    session,
    terms: list[dict],
    target_lang: str | None,
    *,
    start: date | None = None,
    end: date | None = None,
    days: int | None = None,
    country: str | None = None,
) -> list[dict]:
    """The MENTION languages behind a displayed keyword's label (M11) and the ring members
    behind its translation (M12), read for the rows a surface displays and no others.

    Runs after :func:`_annotate_translations`, which names ONE source language per row:
    ``Keyword.language``, the majority of the keyword's mentions (Q414). Keys are
    language-agnostic (Q416 keys a term by its lemma alone), so one key can hold English
    ``errors`` and Spanish ``errores`` at once, and a Spanish majority then tagged the
    English word "in Spanish" in the English UI. So for every row whose label draws a
    language (a translation, or a foreign-word tag) the recorded languages of its OWN
    mentions are counted, and when they are several, or one other than the tag's, the row
    carries them as ``mention_languages`` ({language: mentions}) for the label to name.
    Making the key itself language-aware is a change to stored keys and is not done here.

    A row the ladder resolved to a verified ring (a SOLO row -- a merged ring row already
    carries its breakdown) gains that ring's members present in the corpus, with their
    per-language mention counts, as ``language_breakdown``: the shape
    :func:`trending` emits on a ring row, so the hover's existing branch renders it (Q418).

    THE SCOPE IS THE ROW'S OWN. Pass ``start``/``end`` (``end`` EXCLUSIVE) and ``days`` when
    the row's own number is windowed, as on the trend surfaces; leave them out and the
    counts are the whole corpus. Every row given counts says which (``language_counts_scope``
    = ``"window"`` with ``language_counts_days``, ``"corpus"``, or ``"country"`` when a
    country filter narrows a whole-corpus read), so the hover can say what they cover.

    Counts only. A mention written before its language was recorded (Q414's column has no
    backfill) counts under ``"?"`` -- never guessed from the keyword's majority, which is
    the very figure this corrects -- and it never makes a split on its own.
    """
    tl = (target_lang or "").strip().casefold()
    if not tl or session is None or not terms:
        return terms
    from src.analytics import equivalence

    windowed = start is not None or end is not None
    scope = "window" if windowed else ("country" if country else "corpus")

    def _scoped(r: dict) -> None:
        r["language_counts_scope"] = scope
        if scope == "window" and days:
            r["language_counts_days"] = int(days)

    own: dict[str, list[dict]] = {}  # casefolded key -> the rows whose label names a language
    ringed: list[tuple[dict, str]] = []  # (solo row, the ring its translation came from)
    for r in terms:
        if r.get("ring_id"):
            # A merged ring row's breakdown was summed over this same scope by its caller.
            if r.get("language_breakdown") and not r.get("language_counts_scope"):
                _scoped(r)
            continue
        norm = (r.get("normalized") or "").strip()
        src = (r.get("translation_source_lang") or "").casefold()
        tier = r.get("translation_tier")
        if not norm or not src or src == tl or tier not in (
            equivalence.TIER_VERIFIED, equivalence.TIER_TENTATIVE, equivalence.TIER_UNTRANSLATED
        ):
            continue
        own.setdefault(equivalence._norm(norm), []).append(r)
        if tier == equivalence.TIER_VERIFIED and not r.get("language_breakdown"):
            rid = equivalence.resolve_translation(src, norm, tl).ring_id
            if rid:
                ringed.append((r, rid))
    if not own:
        return terms

    wanted: set[str] = set(own)
    members_of: dict[str, tuple[tuple[str, str], ...]] = {}
    for _r, rid in ringed:
        meta = equivalence.ring_meta(rid)
        members_of[rid] = tuple(meta.members) if meta else ()
        wanted.update(t for _lg, t in members_of[rid])
    # An entity key keeps its acronym's case (``USA``) while ring members are written
    # casefolded, so both spellings are asked for and the answer is folded back.
    ask = sorted(wanted | {w.upper() for w in wanted})
    counts: dict[str, dict[str, int]] = {}
    for i in range(0, len(ask), _IN_CHUNK):
        chunk = ask[i : i + _IN_CHUNK]
        q = (
            session.query(Keyword.normalized_term, KeywordMentionRead.language, func.sum(KeywordMentionRead.count))
            .join(KeywordMentionRead, KeywordMentionRead.keyword_id == Keyword.id)
            .filter(Keyword.normalized_term.in_(chunk))
        )
        if start is not None:
            q = q.filter(KeywordMentionRead.observed_on >= start)
        if end is not None:
            q = q.filter(KeywordMentionRead.observed_on < end)
        if country:
            q = q.filter(KeywordMentionRead.country == country.lower())
        for norm, lang, n in q.group_by(Keyword.normalized_term, KeywordMentionRead.language):
            key = equivalence._norm(norm or "")
            lg = (lang or "").strip().casefold() or "?"
            per = counts.setdefault(key, {})
            per[lg] = per.get(lg, 0) + int(n or 0)

    for key, rows in own.items():
        per = counts.get(key) or {}
        known = {lg: n for lg, n in per.items() if lg != "?" and n > 0}
        if not known:
            continue
        for r in rows:
            src = (r.get("translation_source_lang") or "").casefold()
            if len(known) > 1 or src not in known:
                r["mention_languages"] = dict(sorted(known.items(), key=lambda kv: (-kv[1], kv[0])))
                _scoped(r)
    for r, rid in ringed:
        breakdown: dict[str, int] = {}
        members: list[dict] = []
        unrecorded: set[str] = set()
        for lg, term in members_of.get(rid, ()):
            per = counts.get(equivalence._norm(term)) or {}
            n = per.get(lg.casefold(), 0)
            if n > 0:
                breakdown[lg] = breakdown.get(lg, 0) + n
                members.append({"term": term, "language": lg, "mentions": n})
            if per.get("?"):
                unrecorded.add(equivalence._norm(term))
        missing = sum((counts.get(t) or {}).get("?", 0) for t in unrecorded)
        if missing:
            breakdown["?"] = missing
        if breakdown:
            r["language_breakdown"] = dict(sorted(breakdown.items(), key=lambda kv: (-kv[1], kv[0])))
            # Not ``members``: a family row already carries its forms under that name.
            r["translation_ring_members"] = sorted(
                members, key=lambda m: (-m["mentions"], m["language"])
            )
            _scoped(r)
    return terms


def _bucket_key(d: date, bucket: str) -> str:
    if bucket == "day":
        return d.isoformat()
    if bucket == "month":
        return d.strftime("%Y-%m")
    return d.strftime("%G-W%V")  # ISO week


def _bucket_span(d: date, bucket: str) -> tuple[date, date]:
    """The first and last day of the bucket ``d`` falls in — ``_bucket_key``'s inverse.

    A brush drawn over a bucketed chart can only honestly select WHOLE buckets. The
    reader is looking at one bar per week or per month; a day-precise span can cut one in
    half, and then the bar they see inside the band contributes only part of its height —
    or, as measured on the demo corpus, NONE of it: a week bar drawn at its Monday
    (2026-06-22) whose every mention fell on 2026-06-28 sat inside a span ending 06-26,
    so four visible bars summing to 65 were reported as 50. Expanding to bucket edges is
    what makes the number agree with the bars.
    """
    if bucket == "day":
        return d, d
    if bucket == "month":
        first = d.replace(day=1)
        nxt = (first.replace(year=first.year + 1, month=1) if first.month == 12
               else first.replace(month=first.month + 1))
        return first, nxt - timedelta(days=1)
    monday = d - timedelta(days=d.weekday())        # ISO week, Monday-based
    return monday, monday + timedelta(days=6)


def _mention_series(session, ids, *, bucket: str, country: str | None) -> list[dict]:
    """``[{date, count}]`` over a set of keyword ids — the shared trend arithmetic.

    Chunked at ``_IN_CHUNK`` because a ring can carry more forms than SQLite's historical
    ~999 bound-variable ceiling once the reader turns the fan-out cap off; summing the
    per-chunk buckets is exact, since a bucket key is a date and addition commutes.
    """
    buckets: dict[str, int] = {}
    for i in range(0, len(ids), _IN_CHUNK):
        chunk = ids[i : i + _IN_CHUNK]
        q = session.query(KeywordMentionRead.observed_on, func.sum(KeywordMentionRead.count)).filter(
            KeywordMentionRead.keyword_id.in_(chunk),
            KeywordMentionRead.observed_on.isnot(None),
            not_counted(KeywordMentionRead.article_id),  # R101
        )
        if country:
            q = q.filter(KeywordMentionRead.country == country.lower())
        for d, c in q.group_by(KeywordMentionRead.observed_on).all():
            k = _bucket_key(d, bucket)
            buckets[k] = buckets.get(k, 0) + int(c or 0)
    return [{"date": k, "count": v} for k, v in sorted(buckets.items())]


def _distinct_articles(session, ids) -> int:
    """DISTINCT articles across a set of keyword ids — one article counted ONCE.

    This is the "single total" Q509's note asks for, and it is why the per-language
    figures beside it cannot be added up: an article carrying two forms of the concept
    appears in two language buckets and in this number exactly once.

    Over more than one chunk the distinct set is assembled in Python rather than summed,
    because summing per-chunk distinct counts would count such an article twice — the
    error the number exists to avoid.

    The mentions kept for a lost article (a stand-in row of a salvage copy, E3) are left
    out in BOTH branches: this is the centre ``concept_arms`` prints beside arms that
    already leave them out, and the ``articles`` ``trend`` prints, so one payload counts one
    population.
    """
    if len(ids) <= _IN_CHUNK:
        return int(
            session.query(func.count(func.distinct(KeywordMentionRead.article_id)))
            .filter(
                KeywordMentionRead.keyword_id.in_(ids),
                not_a_stand_in_article_id(KeywordMentionRead.article_id),
                not_counted(KeywordMentionRead.article_id),  # R101
            )
            .scalar()
            or 0
        )
    seen: set[int] = set()
    for i in range(0, len(ids), _IN_CHUNK):
        chunk = ids[i : i + _IN_CHUNK]
        for (aid,) in (
            session.query(KeywordMentionRead.article_id)
            .filter(
                KeywordMentionRead.keyword_id.in_(chunk),
                not_a_stand_in_article_id(KeywordMentionRead.article_id),
                not_counted(KeywordMentionRead.article_id),  # R101
            )
            .distinct()
            .all()
        ):
            seen.add(int(aid))
    return len(seen)


def _keyword_points(
    session, keyword_id: int, *, bucket: str, country: str | None, lo: date | None = None, hi: date | None = None
) -> list[dict]:
    """One keyword's mentions per ``bucket``, oldest first; over the days ``[lo, hi]`` alone when they are given."""
    q = session.query(KeywordMentionRead.observed_on, func.sum(KeywordMentionRead.count)).filter(
        KeywordMentionRead.keyword_id == keyword_id,
        KeywordMentionRead.observed_on.isnot(None),
        not_counted(KeywordMentionRead.article_id),  # R101
    )
    if lo is not None:
        q = q.filter(KeywordMentionRead.observed_on >= lo)
    if hi is not None:
        q = q.filter(KeywordMentionRead.observed_on <= hi)
    if country:
        q = q.filter(KeywordMentionRead.country == country.lower())
    buckets: dict[str, int] = {}
    for d, c in q.group_by(KeywordMentionRead.observed_on):
        key = _bucket_key(d, bucket)
        buckets[key] = buckets.get(key, 0) + int(c or 0)
    return [{"date": k, "count": v} for k, v in sorted(buckets.items())]


def trend(
    session,
    term: str,
    *,
    bucket: str = "week",
    country: str | None = None,
    concept: Any = None,
    undated: bool = False,
) -> dict:
    """Mention volume over time for one keyword — or for its whole RING (Q417).

    ``undated=True`` (row 459, R853; the chart endpoint asks for it, the other callers keep the payload they had) adds
    an ``undated`` block: how many of the articles behind these points have no date of their own and are therefore drawn
    at their collection date, and how many of those carry the feed's date (:mod:`src.analytics.undated`).

    ``concept`` is the :class:`ConceptKeywords` the caller resolved ONCE for this tab
    (Q501). When it names a ring the corpus actually carries, the series is summed over
    every form of the concept and a per-language breakdown rides along for the hover;
    otherwise this is byte-identical to the single-keyword behaviour that preceded it.
    """
    # EXACT ONLY (audit §4.1, P0, 2026-09-08): this is a chart/hover LABEL surface --
    # "resolved" is rendered as the answer, not a candidate. See resolve_keyword's
    # exact= docstring for why the fuzzy LIKE fallback must never reach here. The ring
    # path is exact by construction: every form is matched on normalized_term equality.
    if concept is not None and concept.is_ring:
        ids = concept.ids
        points = _mention_series(session, ids, bucket=bucket, country=country)
        primary = concept.primary
        out = {
            "term": term,
            "bucket": bucket,
            "resolved": (
                {
                    "term": primary.term,
                    "normalized": primary.normalized_term,
                    "kind": kind_of(primary),
                    "language": primary.language,
                }
                if primary is not None
                else None
            ),
            "points": points,
            "total": sum(p["count"] for p in points),
            "articles": _distinct_articles(session, ids),
            "concept": concept_block(concept),
            "by_language": {
                lang: {
                    "points": _mention_series(session, kids, bucket=bucket, country=country),
                    "articles": _distinct_articles(session, kids),
                }
                for lang, kids in sorted(concept.by_language.items())
            },
        }
        if undated:
            out["undated"] = _trend_undated(session, ids, country=country, bucket=bucket)
        return out
    kw = resolve_keyword(session, term, exact=True)
    if kw is None:
        return {"term": term, "resolved": None, "points": [], "total": 0, "articles": 0}
    points = _keyword_points(session, kw.id, bucket=bucket, country=country)
    articles = _distinct_articles(session, [kw.id])
    single: dict[str, Any] = {
        "term": term,
        "bucket": bucket,
        "resolved": {
            "term": kw.term,
            "normalized": kw.normalized_term,
            "kind": kind_of(kw),
            "language": kw.language,
        },
        "points": points,
        "total": sum(p["count"] for p in points),
        "articles": int(articles),
    }
    if undated:
        single["undated"] = _trend_undated(session, [kw.id], country=country, bucket=bucket)
    return single


def _trend_undated(session, ids, *, country: str | None, bucket: str) -> dict:
    """Row 459 (R853): the undated block over EXACTLY the mention rows :func:`trend` sums (the same keyword ids, the
    same ``observed_on IS NOT NULL``, country and R101/R830 slice). A ring with more forms than one bound-variable chunk
    is "not counted" rather than counted in part."""
    from src.analytics.undated import KIND_COLLECTION, not_counted_block, undated_by_bucket

    if not ids or len(ids) > _IN_CHUNK:
        return not_counted_block(KIND_COLLECTION)
    sel = select(KeywordMentionRead.observed_on, KeywordMentionRead.article_id).where(
        KeywordMentionRead.keyword_id.in_(list(ids)),
        KeywordMentionRead.observed_on.isnot(None),
        not_counted(KeywordMentionRead.article_id),  # R101 / R830, as the points
    )
    if country:
        sel = sel.where(KeywordMentionRead.country == country.lower())
    return undated_by_bucket(session, sel, kind=KIND_COLLECTION, bucket_key=lambda d: _bucket_key(d, bucket))


# The brush cap. Bounds the id list a selection can hand to the analysis window, which
# itself caps at 5000 (_SQLITE_SAFE_IN_CAP downstream) -- matching it here means the
# disclosure is computed where the truncation happens, rather than silently downstream.
_BRUSH_ID_CAP = 5000


def trend_range_article_ids(
    session,
    term: str,
    *,
    start: date,
    end: date,
    bucket: str = "day",
    cap: int = _BRUSH_ID_CAP,
    concept: Any = None,
) -> dict:
    """The articles behind a brushed span of a keyword trend chart.

    WHY THIS RESOLVES ON ``observed_on`` AND NOT ON ``Article.published_at``. The chart's
    x-axis IS ``KeywordMentionRead.observed_on``, which is
    ``(published_at or created_at).date()`` -- a coalesce. The date filter behind Advanced
    search uses ``published_at`` alone, so an article whose publish date could not be
    extracted is plotted on the chart and excluded by that filter. Resolving a brushed
    range through the filter would therefore hand back fewer articles than the bars the
    user just selected were counting, silently. Resolving it here, against the same column
    and the same rows that produced the bar heights, makes the selection inherit the
    chart's own definition of time by construction. The disagreement itself is pinned in
    ``tests/test_chart_time_vs_filter_time.py``.

    TWO NUMBERS, BOTH REPORTED, BECAUSE THEY ARE DIFFERENT QUANTITIES. A bar's height is a
    MENTION total (``trend`` sums ``KeywordMentionRead.count``); the selection is a set of
    ARTICLES. One article mentioning a term three times contributes 3 to the bar and 1 to
    the set. Reporting only one of them would let it stand for the other.

    QUARANTINE (R101). ``trend`` leaves quarantined articles out of its bars, the analysis
    window this selection opens leaves them out (``_query_articles`` always applies
    ``Article.quarantined.isnot(True)``), and so does ``mentions`` here. The ids are still
    read with them and the quarantined ones removed below, so ``quarantined_excluded`` keeps
    saying how many quarantined articles in the range mention the term: the population the
    bars no longer count, stated rather than dropped without a word.

    The quarantine check is deliberately a SECOND, bounded query rather than a join.
    Joining ``keyword_mentions`` to ``articles`` for one small column is this project's
    documented codec trap -- measured at ~26 s of a 32 s wall -- because it drags whole
    article rows (content included) through the SQLCipher codec. Measured plans on a
    120-day fixture: the id query is
    ``SEARCH keyword_mentions USING INDEX ix_mention_keyword_date`` (a seek over small
    mention rows), the mention total is index-only on ``ix_mention_date_keyword``, and the
    quarantine check is index-only on ``idx_article_quarantined`` (SQLite carries the rowid
    in every index, so ``(quarantined)`` covers ``(id, quarantined)``). The join variant
    shows the trap explicitly as ``SEARCH articles USING INTEGER PRIMARY KEY (rowid=?)``.
    """
    # EXACT ONLY (audit §4.1, P0): this brushes the SAME chart ``trend()`` draws, which
    # is now exact-only -- a fuzzy resolution here could hand back a different
    # keyword's articles than the bars the user just selected, silently.
    kw = resolve_keyword(session, term, exact=True)
    if kw is None or start > end:
        return {
            "term": term,
            "resolved": None,
            "bucket": bucket,
            "article_ids": [],
            "articles": 0,
            "mentions": 0,
            "quarantined_excluded": 0,
            "capped": False,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "method": _BRUSH_METHOD,
            "caveat": _BRUSH_CAVEAT,
        }

    # WHOLE BUCKETS. A brush over a chart drawn in weeks or months can only honestly
    # select what that chart can distinguish, so the span is widened to the edges of the
    # buckets it touches. Without this a bar sitting inside the band could contribute part
    # of its height, or none of it, and the reported total would disagree with the bars the
    # reader just selected -- measured at 65 drawn vs 50 reported on the demo corpus.
    # bucket="day" is the identity case, so a day-resolution caller is unchanged.
    start, _ = _bucket_span(start, bucket)
    _, end = _bucket_span(end, bucket)
    in_range = (
        KeywordMentionRead.keyword_id.in_(_concept_seed_ids(concept, kw)),
        KeywordMentionRead.observed_on >= start,
        KeywordMentionRead.observed_on <= end,
    )
    ids = [
        r[0]
        for r in session.query(KeywordMentionRead.article_id).filter(*in_range).distinct().all()
    ]
    mentions = int(
        session.query(func.sum(KeywordMentionRead.count))
        .filter(*in_range, not_counted(KeywordMentionRead.article_id))  # R101: the bars' own total
        .scalar()
        or 0
    )

    # Bounded quarantine removal, chunked under SQLite's variable ceiling via the
    # module's own _IN_CHUNK rather than a second copy of the same 900. It asks for the
    # ids that ARE quarantined (``IS 1`` seeks the covering index whether or not the
    # table was ever analysed) and subtracts them: ``IS NOT 1`` probes one article row
    # per id until the first ANALYZE (12.8 MiB per 900 ids, measured). A stand-in
    # article is quarantined, so it is subtracted here with the rest.
    openable: list[int] = []
    for i in range(0, len(ids), _IN_CHUNK):
        chunk = ids[i : i + _IN_CHUNK]
        rows = (
            session.query(Article.id)
            .filter(Article.id.in_(chunk), Article.quarantined.is_(True))
            .all()
        )
        held = {r[0] for r in rows}
        # R830: an article still queued for screening is out of the bars' total (``not_counted`` above), so it is out of
        # the selection too; it is counted with the excluded ones.
        held |= {int(r[0]) for r in session.execute(pending_ids_select().where(ScreeningPending.article_id.in_(chunk)))}
        # R856 (4): so is an article of a source whose delete is open.
        held |= {int(r[0]) for r in session.execute(deleting_ids_select().where(Article.id.in_(chunk)))}
        openable.extend(aid for aid in chunk if aid not in held)

    excluded = len(ids) - len(openable)
    capped = len(openable) > cap
    return {
        "term": term,
        "resolved": {"term": kw.term, "normalized": kw.normalized_term, "kind": kind_of(kw)},
        "article_ids": openable[:cap],
        "articles": len(openable),
        "mentions": mentions,
        "quarantined_excluded": excluded,
        "capped": capped,
        "bucket": bucket,
        # the EFFECTIVE span after bucket expansion -- what was actually selected, which a
        # caller must display instead of the raw drag, or it reports a span it did not use
        "start": start.isoformat(),
        "end": end.isoformat(),
        "method": _BRUSH_METHOD,
        "caveat": _BRUSH_CAVEAT,
    }


# Fixed strings so they are keyable for translation -- a value interpolated into either
# would make the key vary per corpus and no locale entry could ever match it.
_BRUSH_METHOD = (
    "Articles whose mentions of this keyword fall in the selected span, matched on the "
    "same article date the chart plots and widened to whole chart buckets so the count "
    "agrees with the bars. Quarantined articles are excluded."
)
_BRUSH_CAVEAT = (
    "A bar's height counts mentions, not articles: one article mentioning the term "
    "several times raises the bar more than it adds to this selection."
)


def _counter_rows_without_pending(session, q, want: int) -> list:
    """The first ``want`` ``(Keyword, mentions, articles)`` rows of ``q`` by mentions, descending, with the articles still
    queued for screening taken out of the counters at query time (R830). The counters include such an article until it is
    judged. With nothing queued this is the index-only read it always was; while anything is queued, the queued articles'
    share is summed once per keyword (their own mention rows, through the ``article_id`` index) and the counters are
    ordered by what is left: one pass over the keywords, never a page walk that a queue covering the top of the list
    would stretch to the whole table."""
    from src.analytics.quarantine_scope import _deleting_contributions, any_deleting

    # R856 (4): a source whose delete is open holds a share of the counters (its shared mentions, and its segment rows'
    # stored shifts). It names a bounded set of keywords, so the first ``want`` + that many rows are read and its share
    # taken off here: no keyword outside that set changes, and at most that many fall below the ``want``-th.
    leaving = _deleting_contributions(session) if any_deleting(session) else {}
    rows = _counter_rows_without_queued(session, q, want + len(leaving))
    if not leaving:
        return rows[:want]
    out = []
    for k, mm, aa in rows:
        dm, da = leaving.get(int(k.id), (0, 0))
        if int(mm or 0) - dm > 0:
            out.append((k, int(mm or 0) - dm, max(0, int(aa or 0) - da)))
    out.sort(key=lambda r: -r[1])  # stable: equal counts keep the index order the read gave them
    return out[:want]


def _counter_rows_without_queued(session, q, want: int) -> list:
    """:func:`_counter_rows_without_pending`'s read with the articles queued for screening taken off (R830)."""
    from sqlalchemy import func as _f

    from src.analytics.quarantine_scope import any_pending, quarantined_ids_select

    if not any_pending(session):
        return q.order_by(Keyword.mention_count.desc()).limit(want).all()
    p = (
        select(
            KeywordMentionRead.keyword_id.label("kid"),
            _f.sum(KeywordMentionRead.count).label("pm"),
            _f.count(_f.distinct(KeywordMentionRead.article_id)).label("pa"),
        )
        .where(
            KeywordMentionRead.article_id.in_(pending_ids_select()),
            KeywordMentionRead.article_id.not_in(quarantined_ids_select()),
        )
        .group_by(KeywordMentionRead.keyword_id)
        .subquery()
    )
    m = Keyword.mention_count - _f.coalesce(p.c.pm, 0)
    a = Keyword.article_count - _f.coalesce(p.c.pa, 0)
    rows = (
        q.outerjoin(p, p.c.kid == Keyword.id)
        .with_entities(Keyword, m.label("m"), a.label("arts"))
        .filter(m > 0)
        .order_by(m.desc())
        .limit(want)
        .all()
    )
    return [(k, int(mm or 0), max(0, int(aa or 0))) for k, mm, aa in rows]


def _counter_basis(session) -> dict | None:
    """The maintained counters' honesty envelope (``exact``/``estimated``), or None when it cannot be read."""
    from src.analytics.store import counter_basis_or_none

    return counter_basis_or_none(session)


def top_terms(
    session,
    *,
    days: int | None = None,
    country: str | None = None,
    kind: str | None = None,
    limit: int = 20,
    group: bool = False,
    target_lang: str | None = None,
    end: date | None = None,
) -> dict:
    """Most-mentioned keywords (optionally within a window / country / kind).

    ``end`` (EXCLUSIVE upper bound, additive 2026-08-01) anchors ``days`` to a CLOSED
    period rather than to today, so a result can be reproduced later: the window
    becomes exactly ``[end - days, end)``, half-open, so consecutive periods tile
    with no gap and no double-counted boundary day.

    With ``end=None`` the legacy window is preserved BYTE-FOR-BYTE, including its
    inclusive-of-today shape (``observed_on >= today - days``, which spans days + 1
    calendar days). That width is deliberately NOT changed here: unlike ``trending``
    -- where the extra day was normalised against a nominal width and so inflated a
    published ratio -- ``top_terms`` is an ordering with no rate, so the extra day
    costs no correctness, and narrowing it would silently change what Home and
    Insights list. Making the two consistent is a separate, visible decision.

    ``target_lang`` makes the rows language-aware: each row whose concept has a
    verified ring translation into that language gains ``translation`` (see
    :func:`_annotate_translations`), so the reader sees foreign keywords WITH a
    translation rather than being shown only their own language.

    With ``group=True`` the surface variants of one entity are merged into a single
    family (``Trump`` / ``Trump's`` / ``Donald Trump`` -> one row) for display, with
    summed mentions and the member forms listed — see src/analytics/families.py.
    """
    _rollup_rows: list[dict] | None = None
    if not days and not country:
        # CORPUS-WIDE top-N (the hot Home grouped view): read the denormalised
        # per-keyword counters maintained at index time instead of joining +
        # GROUP BY-ing the whole keyword_mentions table. mention_count == SUM(count)
        # and article_count == COUNT(DISTINCT article_id) BY CONSTRUCTION (see
        # src/analytics/store.py + tests/test_keyword_counters.py), so the rows are
        # byte-identical — but this is an index-only scan (idx_keyword_counter_freshness),
        # never the mention join that dragged article pages through the SQLCipher
        # codec. ``mention_count > 0`` reproduces the inner-join's "has mentions"
        # filter (a counter is 0 iff the keyword has no mentions).
        q = session.query(
            Keyword,
            Keyword.mention_count.label("m"),
            Keyword.article_count.label("arts"),
        ).filter(Keyword.mention_count > 0)
        q = _apply_kind(q, kind)
        rows = _counter_rows_without_pending(session, q, limit * 4)
    else:
        # Windowed / per-country: the corpus-wide counters cannot serve a scoped
        # SUM, so this path aggregates the mention table (filtered, then grouped) — UNLESS
        # the opt-in in-memory rollup can serve the TIME window (it can't do per-country),
        # in which case we sum the tiny rollup instead of scanning mentions. The rollup
        # returns rows in the SAME shape/order this query would, so the honesty layers
        # below (hidden-word filter, families, rings, translations) are byte-identical.
        rows = []
        # The rollup serves a TRAILING day count only (windowed_rows takes days=), so an
        # explicit `end` -- a closed period -- cannot be served from it and falls through
        # to the live query rather than being answered for the wrong window.
        if days and not country and end is None:
            from src.analytics import rollup_serve

            _rollup_rows = rollup_serve.windowed_rows(session, days=days, kind=kind, limit=limit * 4)
        if _rollup_rows is None:  # not opted in / not built / per-country / end -> live query
            q = session.query(
                Keyword,
                func.sum(KeywordMentionRead.count).label("m"),
                func.count(func.distinct(KeywordMentionRead.article_id)).label("arts"),
            ).join(KeywordMentionRead, KeywordMentionRead.keyword_id == Keyword.id)
            # R101: the rollup above and the corpus-wide counters leave a quarantined article out, so this does too,
            # or the same call would answer differently depending on which of them served it.
            q = q.filter(not_counted(KeywordMentionRead.article_id))
            if days and end is not None:
                # Exact half-open [end - days, end): a closed, reproducible period.
                q = q.filter(
                    KeywordMentionRead.observed_on >= end - timedelta(days=days),
                    KeywordMentionRead.observed_on < end,
                )
            elif days:
                q = q.filter(KeywordMentionRead.observed_on >= date.today() - timedelta(days=days))
            if country:
                q = q.filter(KeywordMentionRead.country == country.lower())
            q = _apply_kind(q, kind)
            rows = (
                q.group_by(Keyword.id)
                .order_by(func.sum(KeywordMentionRead.count).desc())
                .limit(limit * 4)
                .all()
            )
    is_hidden = _hidden_predicate()
    cap = limit * 4 if group else limit
    terms = []
    stored_lang: dict[str, str | None] = {}
    if _rollup_rows is not None:
        # Rollup rows are already {term, normalized, kind, language, mentions, articles};
        # apply the SAME hidden-word filter + cap the live path applies.
        for r in _rollup_rows:
            if is_hidden(r["normalized"]):
                continue
            stored_lang[r["normalized"]] = r["language"]
            terms.append(dict(r))
            if len(terms) >= cap:
                break
    else:
        for k, m, a in rows:
            if is_hidden(k.normalized_term):
                continue
            stored_lang[k.normalized_term] = k.language
            terms.append(
                {
                    "term": k.term,
                    "normalized": k.normalized_term,
                    "kind": kind_of(k),
                    "language": k.language,
                    "mentions": int(m),
                    "articles": int(a),
                }
            )
            if len(terms) >= cap:
                break
    ringed = False
    if group:
        from src.analytics import equivalence
        from src.analytics.families import build_families

        overrides = load_overrides(session)
        terms = [f.to_dict() for f in build_families(terms, overrides)]
        # Layer cross-language rings ON TOP of the (within-language) families.
        merged = equivalence.merge_equivalents(
            terms, lang_of=_ring_lang_of(session, stored_lang), overrides=overrides
        )
        ringed = any(t.get("ring_id") for t in merged)
        terms = merged
    terms = terms[:limit]
    _annotate_translations(
        terms, target_lang, stored_lang, _tentative_for(session, terms, target_lang)
    )
    # The row's own scope (M12): the window the counts above were summed over, or the
    # whole corpus. `end=None` keeps the legacy inclusive-of-today lower bound.
    if days:
        _lo = (end - timedelta(days=days)) if end is not None else (date.today() - timedelta(days=days))
        annotate_label_languages(
            session, terms, target_lang, start=_lo, end=end, days=days, country=country
        )
    else:
        annotate_label_languages(session, terms, target_lang, country=country)
    out: dict[str, Any] = {
        "count": len(terms),
        "days": days,
        "country": country,
        "kind": kind,
        "grouped": group,
        "terms": terms,
    }
    if _rollup_rows is not None and days:  # disclose the served source + as-of (honesty by construction)
        from src.analytics import rollup_serve

        out["basis"] = rollup_serve.basis(days)
    if ringed:
        out["rings_merged"] = True
        out["caveat"] = _RING_CAVEAT
    return out


#: Articles one statement of :func:`_corpus_keyword_rows` reads. The statement for a slice finishes
#: before the next starts, so a reader is never open for longer than ``CORPUS_KEYWORD_SLICE`` articles'
#: mention rows (about forty each). Small enough that a pin report cannot name this read for minutes,
#: large enough that the 800-article samples the audits pass cost eight statements, not eight hundred.
#: The bound holds when the planner starts from the article; with a ``kind`` it can start from the keywords
#: instead and then each slice scans every keyword of that kind (OPEN_QUEUE: read chunking, N5).
CORPUS_KEYWORD_SLICE = 100


#: The per-connection answer of :func:`_mention_pair_unique`, keyed by ``PRAGMA schema_version`` so a
#: DROP or CREATE of any index (the row 407 window, a test) is seen on the next call.
_PAIR_UNIQUE_INFO_KEY = "oo_mention_pair_unique"


def _mention_pair_unique(session) -> bool:
    """True only when SQLite itself says each (keyword_id, article_id) pair occurs once in what
    ``keyword_mentions_all`` reads: a UNIQUE index on the view's one table over exactly those two columns,
    and the view is the model's own single-table SELECT. Then a slice's ``count(DISTINCT article_id)``
    per keyword equals its ``count(*)`` (row 544). Anything else, including another backend or a probe
    that fails, answers False and the caller keeps ``count(DISTINCT)``: the shortcut is never assumed.

    Cached on the DBAPI connection (``Connection.info``) under the schema version, so the cost per call is
    one ``PRAGMA schema_version`` and the index walk runs again after any schema change."""
    try:
        conn = session.connection()
        if conn.dialect.name != "sqlite":
            return False
        version = conn.exec_driver_sql("PRAGMA schema_version").scalar()
        cached = conn.info.get(_PAIR_UNIQUE_INFO_KEY)
        if cached is not None and cached[0] == version:
            return bool(cached[1])
        from src.database.derived_views import _norm
        from src.database.models import MENTIONS_VIEW, mentions_view_sql

        view_sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='view' AND name=?", (MENTIONS_VIEW,)
        ).scalar()
        ok = view_sql is not None and _norm(view_sql) == _norm(mentions_view_sql())
        if ok:
            ok = False
            for row in conn.exec_driver_sql("PRAGMA index_list(keyword_mentions)").fetchall():
                # (seq, name, unique, origin, partial): a partial unique index does not cover every row
                if not row[2] or (len(row) > 4 and row[4]):
                    continue
                cols = [r[2] for r in conn.exec_driver_sql(f'PRAGMA index_info("{row[1]}")').fetchall()]
                # an expression column reads as None: such an index is not the pair index (and must not stop the walk)
                if None not in cols and sorted(cols) == ["article_id", "keyword_id"]:
                    ok = True
                    break
        conn.info[_PAIR_UNIQUE_INFO_KEY] = (version, ok)
        return ok
    except Exception as exc:  # noqa: BLE001 - a failed probe means the slower, always-correct count
        _LOG.debug("mention pair-uniqueness probe failed (%s); counting DISTINCT", type(exc).__name__)
        return False


class _MentionsFirstJoin(Join):
    """An inner join that SQLite must run left table first (row 561): compiled as ``CROSS JOIN ... ON`` there, which
    SQLite's planner never reorders (its query-planner documentation, "Manual Control Of Query Plans Using CROSS
    JOIN"); any other dialect gets the plain ``JOIN``. Same rows, same meaning: only the loop order is pinned."""

    inherit_cache = True


@compiles(_MentionsFirstJoin, "sqlite")
def _compile_mentions_first_join(join, compiler, **kw):  # noqa: ANN001, ANN201 - SQLAlchemy's compiler hook
    kw.pop("asfrom", None)
    linter = kw.get("from_linter")
    if linter is not None:
        linter.edges.update(itertools.product(join.left._from_objects, join.right._from_objects))
    return (
        join.left._compiler_dispatch(compiler, asfrom=True, **kw)
        + " CROSS JOIN "
        + join.right._compiler_dispatch(compiler, asfrom=True, **kw)
        + " ON "
        + join.onclause._compiler_dispatch(compiler, **kw)
    )


def _mentions_then_keywords():
    """``keyword_mentions_all`` joined to ``keywords``, mentions looped first on SQLite (row 561). With a kind filter and
    a large IN list of article ids the planner otherwise flips to the keywords side: every keyword of the kind through
    ``idx_keyword_is_entity``, then one probe of ``ix_mention_covering`` per keyword per id (measured at 1M: 18 s became
    21 min at 10,000 ids a slice, and the threshold depends on the store's own statistics)."""
    km = KeywordMentionRead.__table__
    kw = Keyword.__table__
    return _MentionsFirstJoin(km, kw, kw.c.id == km.c.keyword_id)


def _corpus_keyword_rows(session, article_ids, kind, take: int, files=None) -> list[tuple[Any, int, int]]:
    """``[(Keyword, mentions, articles)]`` for the top ``take`` keywords of an article set, ordered by
    how many of the set's articles mention the keyword, then by mentions, then by keyword id.

    The set is read a SLICE of articles at a time (``CORPUS_KEYWORD_SLICE``), one finished statement per
    slice, and the slices' sums are added. That is exact, not an approximation: ``SUM(count)`` adds
    across disjoint article sets, and so does the number of DISTINCT articles because a slice holds
    each article once (the ids are de-duplicated first: a repeated id must count once, as ``IN`` does).
    Memory is the keywords of the set, as ints; the ORM ``Keyword`` rows are loaded for the ``take`` that
    survive only. Why not one statement: the same reason as ``windowed_group_counts``, a statement that
    is running is a reader a WAL checkpoint cannot pass (the 10-06 hP bundle's pin report names
    ``corpus_keywords``, inside ``cursor.execute``). A re-index of an article between two slices is seen
    in whichever state the slice that reached it found; one article's rows never mix states. The session's
    connection goes back to the pool after each slice (``release_between_pieces``: not on a snapshot session),
    so the call holds no pool slot across slices. Ties on both counts break by keyword id, which the single statement left to the sorter.

    THE STATEMENT SHAPE (row 544, output identical, measured 1,025 -> 370 ms of SQL for 10k articles at a
    slice of 100): with no ``kind`` the ``keywords`` join is left out, since only the kind filter needs it;
    the join's other effect, dropping a mention whose keyword row is gone, is kept by the ranking below,
    which walks the ordered totals and skips an id with no ``Keyword`` until ``take`` are found, exactly
    what ranking only the joined rows gives. And ``count(*)`` stands in for ``count(DISTINCT article_id)``
    only while :func:`_mention_pair_unique` confirms the unique (keyword_id, article_id) index, per slice
    (the connection can change between slices)."""
    from src.database.query import release_between_pieces

    # ascending ids (row 545): a slice of neighbouring ids reads neighbouring pages of the covering index, so each page is
    # decrypted and read once rather than once per slice that reaches it (1M, warm: 17.3 -> 14.1 s with no kind, 20.5 ->
    # 16.9-18.2 s for term). Output identical: the slices' sums add the same whatever order the articles come in.
    ids = sorted({int(a) for a in article_ids})
    totals: dict[int, list[int]] = {}
    if files is not None and files.spans_segments(ids):
        # R826 stage 4f: the corpus has articles in segment files; each file sums its own (corpus_files module text)
        from src.analytics import corpus_files

        totals = corpus_files.keyword_totals(session, files, files.readable(ids), CORPUS_KEYWORD_SLICE)
        if kind:
            keep = corpus_files.kind_keyword_ids(session, sorted(totals), kind, _apply_kind)
            totals = {k: v for k, v in totals.items() if k in keep}
        ids = []
    if session.autoflush:
        # the ORM query this replaced autoflushed; the Core read below does not, so a session with pending rows flushes
        # here as it did then (SessionLocal and get_db run with autoflush off, so the app's own reads do nothing here)
        session.flush()
    for part in _chunked(ids, CORPUS_KEYWORD_SLICE):
        spread = (
            func.count()
            if _mention_pair_unique(session)
            else func.count(func.distinct(KeywordMentionRead.article_id))
        )
        q = select(KeywordMentionRead.keyword_id, func.sum(KeywordMentionRead.count), spread)
        if kind:
            q = _apply_kind(q.select_from(_mentions_then_keywords()), kind)
        q = q.where(KeywordMentionRead.article_id.in_(part)).group_by(KeywordMentionRead.keyword_id)
        # a Core read on the session's own connection: plain tuples, no ORM row loading for ~40 rows an article
        for kid, m, a in session.connection().execute(q).fetchall():
            cur = totals.get(kid)
            if cur is None:
                totals[kid] = [int(m or 0), int(a or 0)]
            else:
                cur[0] += int(m or 0)
                cur[1] += int(a or 0)
        release_between_pieces(session)  # the slice is read whole: its connection goes back before the next
    order = lambda kv: (-kv[1][1], -kv[1][0], kv[0])  # noqa: E731 - one total order, used twice
    by_id: dict[int, Any] = {}
    want = take
    while True:
        best = heapq.nsmallest(want, totals.items(), key=order)
        missing = [kid for kid, _ in best if kid not in by_id]
        for part in _chunked(missing, 500):
            for k in session.query(Keyword).filter(Keyword.id.in_(part)).all():
                by_id[k.id] = k
        found = sum(1 for kid, _ in best if kid in by_id)
        if found >= take or len(best) >= len(totals):
            break
        want += take - found  # orphans only (a mention whose keyword row is gone): read further down the order
    return [(by_id[kid], tot[0], tot[1]) for kid, tot in best if kid in by_id][:take]


def corpus_keywords(
    session,
    *,
    article_ids: list[int],
    kind: str | None = None,
    limit: int = 30,
    target_lang: str | None = None,
    files=None,
) -> dict:
    """Top keywords across a GIVEN set of articles (the analysis-window corpus).

    Like ``top_terms`` but scoped to an explicit article set rather than a
    time/country window — so the analysis window can show "the keywords of THESE
    matched articles". Ordered by article SPREAD (how many of the set mention the
    term), then mentions. Hidden/function words are dropped (the shared policy).
    No score — counts only; the caller states the honest method + caveat + n.

    ``target_lang`` makes the rows language-aware (verified ring ``translation`` per
    row) so the analysis window does not show foreign keywords without a translation.
    """
    if not article_ids:
        return {"count": 0, "n_articles": 0, "terms": []}
    rows = _corpus_keyword_rows(session, article_ids, kind, limit * 4, files=files)
    is_hidden = _hidden_predicate()
    terms = []
    for k, m, a in rows:
        if is_hidden(k.normalized_term):
            continue
        terms.append(
            {
                "term": k.term,
                "normalized": k.normalized_term,
                "kind": kind_of(k),
                "language": k.language,
                "mentions": int(m),
                "articles": int(a),
            }
        )
        if len(terms) >= limit:
            break
    _annotate_translations(
        terms, target_lang, None, _tentative_for(session, terms, target_lang)
    )
    annotate_label_languages(session, terms, target_lang)
    out = {"count": len(terms), "n_articles": len(article_ids), "terms": terms}
    note = unsegmented_note(session, article_ids, files=files)
    if note:
        out["unsegmented"] = note  # honest "why so few keywords" disclosure (B1)
    return out


#: The fields a keyword LABEL is drawn from (the translation ladder's output plus the
#: mention languages behind it), copied onto a graph node so the mind map draws the
#: same label every keyword list does (M7). The node's ``id``/``label`` stay the
#: original term: edges and the reader's "open this keyword" click key on it.
_LABEL_FIELDS = (
    "normalized", "translation", "translation_tier", "translation_source_lang",
    "translation_source", "translation_qid", "translation_declined", "translation_model",
    "senses", "mention_languages", "language_breakdown", "translation_ring_members",
    "language_counts_scope", "language_counts_days",
)


def article_graph(
    session, *, article_ids: list[int], limit_nodes: int = 24, target_lang: str | None = None, files=None
) -> dict:
    """A radial keyword mind-map over a GIVEN article set (the reader / analysis
    "corpus of 1+").

    Centre = the most-mentioned keyword; arms = the next keywords sized by mention
    count; every edge goes centre -> arm (deterministic, always OUTWARD — the
    mind-map rule, no cross-tangle). For a single article this is a concept map of
    its keywords; for several it is the set's dominant terms around the lead term.
    Reuses :func:`corpus_keywords` (same hidden-word policy + spread ordering),
    counts only — NO score.

    ``target_lang`` (M7) gives each node the label fields :func:`corpus_keywords`
    computes for that language, so the map shows a foreign keyword the way every
    keyword list does -- translated where a verified ring allows, tagged otherwise --
    instead of as a bare foreign word.
    """
    kw = corpus_keywords(
        session, article_ids=article_ids, limit=max(1, limit_nodes), target_lang=target_lang, files=files
    )
    terms = kw.get("terms", [])
    n_articles = kw.get("n_articles", 0)
    method = said("method", _ARTICLE_MAP_METHOD)
    if not terms:
        empty = {
            "level": "article", "nodes": [], "edges": [], "n_articles": n_articles,
            **method,
            **said("caveat", "Too few keywords indexed for this selection to draw a map yet."),
        }
        # If the emptiness is because the set is in an unsegmented language, say so
        # (the honest "why", not a bare empty map).
        if kw.get("unsegmented"):
            empty["unsegmented"] = kw["unsegmented"]
            empty["caveat"] = kw["unsegmented"]["note"]
            empty.pop("caveat_i18n", None)  # the note is what the caveat says now, not the keyed sentence
        return empty
    def _label(tdat: dict) -> dict:
        return {k: tdat[k] for k in _LABEL_FIELDS if tdat.get(k) not in (None, "", [], {})}

    center = terms[0]
    nodes = [{
        "id": center["term"], "label": center["term"], "kind": "keyword",
        "center": True, "size": 13,
        "mentions": center["mentions"], "articles": center["articles"],
        **_label(center),
    }]
    edges, seen = [], {center["term"]}
    for tdat in terms[1:]:
        if tdat["term"] in seen:
            continue
        seen.add(tdat["term"])
        nodes.append({
            "id": tdat["term"], "label": tdat["term"], "kind": "keyword",
            "size": tdat["mentions"],
            "mentions": tdat["mentions"], "articles": tdat["articles"],
            **_label(tdat),
        })
        edges.append({"a": center["term"], "b": tdat["term"], "weight": tdat["mentions"]})
    graph = {
        "level": "article", "term": center["term"],
        "nodes": nodes, "edges": edges, "n_articles": n_articles,
        **method,
        **said("caveat", "A concept map of the keywords present, not a co-occurrence network; not causation."),
    }
    if kw.get("unsegmented"):  # a mixed-language set: keep the map but disclose the gap
        graph["unsegmented"] = kw["unsegmented"]
    return graph


# The two sentences an empty ring can carry. FIXED TEMPLATES, so the UI translates the frame and leaves the count
# alone (OOI18N.tf, the same {title_i18n, title_vars} discipline as the Home cards); each is keyed x12 in
# src/static/locales. A ring is a GROUP to the user (the naming sweep), so the sentences say group.
_RING_ALL_HIDDEN = (
    "Every keyword of this group in your corpus ({n}) is hidden by the stoplist or your own exclusions, "
    "so there is nothing to count."
)
_RING_NONE_INDEXED = "No indexed keywords in this group yet for your corpus."
_RING_COUNTRY_METHOD = (
    "Mentions of every language member of the ring, grouped by the source's "
    "country. Keywords with no stored language are excluded (conservative). "
    "Counts only."
)
# The caveat of a ring that has mention rows. Keyed x12 and t()'d by the ring map: a reword is re-keyed in
# src/static/locales/*.json. (tests/test_ring_caveat_i18n.py hands this exact sentence to the node test.)
_RING_COUNTRY_CAVEAT = (
    "Coverage by producing-source country, never a credibility ranking or score. "
    "Articles whose source has no country are counted under 'Not mapped (source "
    "country unknown)', never dropped. Co-occurrence in your corpus, never a claim "
    "about the country."
)


def _empty_ring_caveat_parts(session, ring_id: str) -> dict:
    """Why a ring resolved to no keyword: the corpus has not indexed its words yet, or it has them and the stoplist
    (or the user's exclusions) hides every one. The second must not read as the first (R111 step T2).

    Returns ``{"caveat", "caveat_i18n", "caveat_vars"}``: the English sentence (what a consumer without the UI
    reads), the fixed template it was made from and the values that fill it."""
    from src.analytics.group_stats import hidden_group_keyword_count

    n = hidden_group_keyword_count(session, ring_id)
    if n:
        return {"caveat": _RING_ALL_HIDDEN.format(n=n), "caveat_i18n": _RING_ALL_HIDDEN, "caveat_vars": {"n": n}}
    return {"caveat": _RING_NONE_INDEXED, "caveat_i18n": _RING_NONE_INDEXED, "caveat_vars": {}}


def ring_country_split(session, *, ring_id: str, days: int | None = None, limit: int = 40) -> dict:
    """Split a cross-language equivalence RING's coverage by the SOURCE country.

    The trans-language layer already merges (fr:élection + en:election + de:wahl) into
    ONE concept; this asks the multi-perspective question the de-US-centring ethic cares
    about: WHO covers that concept, by the producing source's country? It aggregates the
    ring's keyword mentions across ALL its languages and groups them by Source.country —
    so a user sees, e.g., "the 'inflation' concept: 120 mentions / 30 articles from US
    sources, 45 / 12 from FR, 8 / 3 from BR…".

    Honest by construction: counts ONLY (mentions + distinct-article spread), NO score,
    NO ranking verdict — presence is coverage, not credibility. Membership reuses the
    established language-qualified resolver (``equivalence.ring_of``), so a keyword joins
    only when its stored language matches a ring member (never a fabricated merge); a
    keyword with no stored language is left out (stated in the method). Sources with no
    country are bucketed honestly as ``null`` (unlocated), never dropped or guessed.
    """
    from src.analytics import equivalence
    from src.analytics.filters import hidden_set

    ring = equivalence.ring_meta(ring_id)
    if ring is None:
        return {"ring_id": ring_id, "found": False, "countries": [],
                "caveat": "No such equivalence ring."}
    member_terms = {term for _lang, term in ring.members}
    # Pre-filter in SQL to this ring's member terms, then confirm the language-qualified
    # ring membership in Python (so a term shared across rings/languages is attributed
    # correctly, never fabricated).
    # A member the stoplist hides (`news` in `news-media`) is left out (R111 step T2), as in
    # group_stats.resolve_group_keyword_ids: the list only, not a listing's length rule.
    hidden = hidden_set()
    cand = [
        c
        for c in session.query(Keyword.id, Keyword.language, Keyword.normalized_term)
        .filter(Keyword.normalized_term.in_(member_terms))
        .all()
        if c[2] not in hidden
    ]
    kw_ids = [kid for kid, lang, norm in cand if equivalence.ring_of(lang, norm) == ring_id]
    languages = sorted({lang for _kid, lang, norm in cand
                        if equivalence.ring_of(lang, norm) == ring_id and lang})
    if not kw_ids:
        # 0 here is a real measurement (nothing indexed yet ⇒ no country buckets), not
        # an unmeasured gap, so the counts ride this branch too and a consumer never
        # has to default an absent field into a number.
        return {"ring_id": ring_id, "found": True, "countries": [], "n_keywords": 0,
                "languages": languages, "n_countries": 0, "countries_listed": 0,
                "truncated": False,
                **_empty_ring_caveat_parts(session, ring_id)}
    q = (
        session.query(
            Source.country,
            func.sum(KeywordMentionRead.count).label("m"),
            func.count(func.distinct(KeywordMentionRead.article_id)).label("arts"),
        )
        .join(Article, Article.id == KeywordMentionRead.article_id)
        .join(Source, Source.id == Article.source_id)
        .filter(
            KeywordMentionRead.keyword_id.in_(kw_ids),
            not_a_stand_in_article_id(KeywordMentionRead.article_id),
            not_counted(KeywordMentionRead.article_id),  # R831
        )
    )
    if days and days > 0:
        cutoff = date.today() - timedelta(days=days)
        q = q.filter(Article.published_at >= cutoff)
    rows = q.group_by(Source.country).order_by(func.count(func.distinct(KeywordMentionRead.article_id)).desc()).all()
    # The GROUP BY has already materialised every bucket, so both exact totals below
    # are free -- but a bare ``rows[:limit]`` made two silent claims, and the shipped
    # catalog carries 189 distinct source countries, so the default limit of 40 is
    # reachable on any broadly-covered concept rather than theoretical.
    #
    # (a) The unlocated bucket was ordered like any other, so once more than ``limit``
    #     countries carry the concept it drops out of the payload entirely and the
    #     clickable "not mapped" drill -- the bucket the 2026-07-18 §D ruling names by
    #     hand ("often the largest, and it must be investigable, never a dead end") --
    #     silently vanishes. It survived only because it HAPPENED to be the biggest;
    #     splitting it out BEFORE the limit makes that safe by construction instead.
    # (b) Nothing published the real number of countries, so the only figure a reader
    #     could count -- the polygons on the map, which the frontend announced as
    #     "N countries" -- WAS the cap. The anti-capping ruling (2026-07-18) allows a
    #     cap to bound which examples are listed and never a reported number, so the
    #     list stays bounded and ``n_countries`` reports the exact total beside it.
    located = [(c, m, a) for c, m, a in rows if c]
    # NULL and '' are DISTINCT groups to the GROUP BY and ONE fact to a reader
    # ("source country unknown"), so they are SUMMED rather than picked between --
    # the groups are disjoint (a source has one country value), so adding their
    # distinct-article counts is exact. Defensive rather than observed: no catalog
    # entry ships an empty country today (measured), but `Source.country` is a
    # nullable String(2) with nothing forbidding one. The old code emitted both as
    # separate country:null rows and the frontend kept whichever came last, so the
    # bucket's own numbers could already disagree with the table beside it.
    unlocated = [(m, a) for c, m, a in rows if not c]
    countries = [
        {"country": c, "mentions": int(m or 0), "articles": int(a or 0)}
        for c, m, a in located[:limit]
    ]
    if unlocated:
        countries.append({
            "country": None,
            "mentions": sum(int(m or 0) for m, _a in unlocated),
            "articles": sum(int(a or 0) for _m, a in unlocated),
        })
    return {
        "ring_id": ring_id,
        "found": True,
        "label": ring.label,
        "n_keywords": len(kw_ids),
        "languages": languages,
        "countries": countries,
        # Exact, never the cap: the number of located country buckets that carry this
        # concept, whatever ``limit`` lists. ``countries_listed`` is what the payload
        # actually carries, so a reader (and the map's own label) can state both.
        "n_countries": len(located),
        "countries_listed": min(len(located), limit),
        "truncated": len(located) > limit,
        "method": _RING_COUNTRY_METHOD,
        # Both sentences are keyed x12 and t()'d by the ring map (row R, R5), so a reword
        # here must be re-keyed in src/static/locales/*.json. The unlocated bucket is named
        # by the UI's own label for it, never by the storage word ("null") it once used.
        "caveat": _RING_COUNTRY_CAVEAT,
    }


def ring_country_article_ids(
    session, *, ring_id: str, country: str | None, days: int | None = None, limit: int = 2000,
) -> dict:
    """The exact article ids behind ONE (group, country) cell of ``ring_country_split``'s
    table — the concept-map §D drill (a country bar/row is clickable, never a dead
    end). ``country=None`` resolves the SAME "not mapped" bucket ring_country_split
    reports (a source with no stored country) — the largest bucket is often the
    unlocated one, and it must be investigable too, never a silent drop.

    Reuses the IDENTICAL language-qualified keyword resolution
    (``group_stats.resolve_group_keyword_ids``) that the summary table is built
    from, so a drilled set can never disagree with the number beside it. Bounded
    (never a silent truncation — ``bounded`` discloses when the real count exceeds
    ``limit``); a huge concept in one country still returns a usable exact corpus.
    """
    from src.analytics.equivalence import ring_meta
    from src.analytics.group_stats import resolve_group_keyword_ids

    ring = ring_meta(ring_id)
    if ring is None:
        return {"ring_id": ring_id, "found": False, "article_ids": [], "returned_count": 0}

    kw_ids = resolve_group_keyword_ids(session, ring_id)
    if not kw_ids:
        return {
            "ring_id": ring_id, "found": True, "country": country,
            "article_ids": [], "returned_count": 0, "bounded": False,
            **_empty_ring_caveat_parts(session, ring_id),
        }

    # .distinct() the QUERY method (SELECT DISTINCT), never a bare func.distinct()
    # column wrap — the same pattern corpus_facet_article_ids uses for exact ids.
    q = (
        session.query(KeywordMentionRead.article_id)
        .join(Article, Article.id == KeywordMentionRead.article_id)
        .join(Source, Source.id == Article.source_id)
        .filter(KeywordMentionRead.keyword_id.in_(list(kw_ids)), not_a_stand_in_article_id(KeywordMentionRead.article_id))
        .distinct()
    )
    q = q.filter(Source.country.is_(None)) if country is None else q.filter(Source.country == country)
    if days and days > 0:
        cutoff = date.today() - timedelta(days=days)
        q = q.filter(Article.published_at >= cutoff)
    rows = q.order_by(KeywordMentionRead.article_id).limit(limit + 1).all()
    ids = [int(r[0]) for r in rows]
    bounded = len(ids) > limit
    if bounded:
        ids = ids[:limit]
    return {
        # ``returned_count``, not ``total`` (renamed 2026-09-09). The query asks for
        # ``limit + 1`` rows purely to LEARN whether it was bounded, then truncates —
        # so once ``bounded`` is true the real total is a number this function never
        # computed. Calling the truncated length "total" reported min(real, limit) as
        # if it were the answer, which is the silent-wrong-number shape the honesty
        # rules exist to refuse. No total is invented for the bounded case: a count
        # nobody measured is omitted rather than guessed, the same discipline
        # weights_pin applies when it omits a comparison nothing compared.
        "ring_id": ring_id, "found": True, "country": country,
        "article_ids": ids, "returned_count": len(ids), "bounded": bounded,
        "method": (
            "The exact articles behind this (group, country) cell of the country "
            "breakdown — same keyword resolution and Source-country join as the "
            "summary table. ``returned_count`` is how many ids came back; when "
            "``bounded`` is true that is a floor on the real number, not the total."
        ),
    }


def _distinct_groups(session, conds: tuple, keys: tuple) -> int:
    """How many distinct groups a facet query returns before its ``limit`` (row 397)."""
    sub = session.query(*keys).filter(*conds).group_by(*keys).subquery()
    return int(session.query(func.count()).select_from(sub).scalar() or 0)


def _merged_facet(session, files, article_ids: list[int], facet: str) -> list[tuple[tuple, list]]:
    """Every group of one facet over every corpus file (R826 stage 4f), ranked as the single-file statement ranks them:
    by articles, then mentions (``who``/``where``) or the year, latest first (``when``); remaining ties by the key."""
    from src.analytics import corpus_files

    groups = corpus_files.facet_groups(session, files, files.readable(article_ids), facet)
    if facet == "when":
        return sorted(groups.items(), key=lambda kv: (-kv[1][0], tuple(-ord(ch) for ch in kv[0][0])))
    return sorted(groups.items(), key=lambda kv: (-kv[1][0], -kv[1][1], tuple("" if x is None else str(x) for x in kv[0])))


def corpus_who(session, *, article_ids: list[int], limit: int = 40, files=None) -> dict:
    """WHO (people/orgs) deduced across a GIVEN article set — like who_aggregate
    but scoped to the analysis window's matched articles. Counts only, deduced
    from text, never a confirmed identity."""
    if not article_ids:
        return {"count": 0, "entities": [], "total": 0, "truncated": False}
    if files is not None and files.spans_segments(article_ids):
        groups = _merged_facet(session, files, article_ids, "who")
        entities = [{"name": k[0], "class": k[1], "articles": v[0], "mentions": v[1]} for k, v in groups[:limit]]
        return {"count": len(entities), "entities": entities, "total": len(groups),
                "truncated": len(groups) > len(entities), "caveat": "Deduced from text, never confirmed."}
    arts = func.count(func.distinct(ArticleEntity.article_id))
    men = func.sum(ArticleEntity.mentions)
    rows = (
        session.query(ArticleEntity.name, ArticleEntity.entity_class, arts.label("a"), men.label("m"))
        .filter(ArticleEntity.article_id.in_(article_ids))
        .group_by(ArticleEntity.name, ArticleEntity.entity_class)
        .order_by(arts.desc(), men.desc())
        .limit(limit)
        .all()
    )
    entities = [
        {"name": n, "class": c, "articles": int(a or 0), "mentions": int(m or 0)}
        for n, c, a, m in rows
    ]
    # Row 397 (anti-capping): ``limit`` keeps the chips readable; ``total`` counts
    # every distinct (name, class) group in the matched set, so a cut column says so.
    total = _distinct_groups(
        session, (ArticleEntity.article_id.in_(article_ids),),
        (ArticleEntity.name, ArticleEntity.entity_class),
    )
    return {"count": len(entities), "entities": entities,
            "total": total, "truncated": total > len(entities),
            "caveat": "Deduced from text, never confirmed."}


def corpus_where(session, *, article_ids: list[int], limit: int = 40, files=None) -> dict:
    """WHERE (places) deduced across a GIVEN article set — like where_aggregate
    but scoped to the matched articles. lat/lon when the gazetteer knows the
    place (null otherwise — no fabricated position). Deduced, never confirmed."""
    if not article_ids:
        return {"count": 0, "places": [], "total": 0, "truncated": False}
    if files is not None and files.spans_segments(article_ids):
        groups = _merged_facet(session, files, article_ids, "where")
        places = [{"name": k[0], "country": k[1], "kind": k[2], "lat": v[2], "lon": v[3], "articles": v[0],
                   "mentions": v[1]} for k, v in groups[:limit]]
        return {"count": len(places), "places": places, "total": len(groups),
                "truncated": len(groups) > len(places), "caveat": "Deduced from text, never confirmed."}
    arts = func.count(func.distinct(ArticleMentionedPlace.article_id))
    men = func.sum(ArticleMentionedPlace.mentions)
    rows = (
        session.query(
            ArticleMentionedPlace.name, ArticleMentionedPlace.country,
            ArticleMentionedPlace.kind, func.max(ArticleMentionedPlace.lat),
            func.max(ArticleMentionedPlace.lon), arts.label("a"), men.label("m"),
        )
        .filter(ArticleMentionedPlace.article_id.in_(article_ids))
        .group_by(ArticleMentionedPlace.name, ArticleMentionedPlace.country, ArticleMentionedPlace.kind)
        .order_by(arts.desc(), men.desc())
        .limit(limit)
        .all()
    )
    places = [
        {"name": n, "country": cc, "kind": k, "lat": lat, "lon": lon,
         "articles": int(a or 0), "mentions": int(m or 0)}
        for n, cc, k, lat, lon, a, m in rows
    ]
    total = _distinct_groups(
        session, (ArticleMentionedPlace.article_id.in_(article_ids),),
        (ArticleMentionedPlace.name, ArticleMentionedPlace.country, ArticleMentionedPlace.kind),
    )
    return {"count": len(places), "places": places,
            "total": total, "truncated": total > len(places),
            "caveat": "Deduced from text, never confirmed."}


def corpus_when(session, *, article_ids: list[int], limit: int = 40, files=None) -> dict:
    """WHEN the corpus is ABOUT — a TEMPORAL facet bucketed by YEAR over the
    mentioned-date tags across a GIVEN article set (the dates the text talks about,
    NOT the publication date). Counts only, deduced from text, never confirmed;
    user-rejected date tags are excluded. Cheap: grouped on the article_id-indexed
    ``article_mentioned_date`` table, never an article join."""
    if not article_ids:
        return {"count": 0, "years": [], "total": 0, "truncated": False}
    if files is not None and files.spans_segments(article_ids):
        groups = _merged_facet(session, files, article_ids, "when")
        years = [{"year": k[0], "articles": v[0], "mentions": v[1]} for k, v in groups[:limit]]
        return {"count": len(years), "years": years, "total": len(groups),
                "truncated": len(groups) > len(years), "caveat": "Deduced from text, never confirmed."}
    yr = func.strftime("%Y", ArticleMentionedDate.mentioned_on)
    # A date the year cannot be read from is left out BEFORE the limit (row 397):
    # filtered after it, a null bucket took one of the ``limit`` places and the
    # column came back short while more years existed.
    where = (
        ArticleMentionedDate.article_id.in_(article_ids),
        ArticleMentionedDate.status != "rejected",
        yr.isnot(None),
        yr != "",
    )
    arts = func.count(func.distinct(ArticleMentionedDate.article_id))
    men = func.count(ArticleMentionedDate.id)
    rows = (
        session.query(yr.label("y"), arts.label("a"), men.label("m"))
        .filter(*where)
        .group_by(yr)
        .order_by(arts.desc(), yr.desc())
        .limit(limit)
        .all()
    )
    years = [
        {"year": y, "articles": int(a or 0), "mentions": int(m or 0)}
        for y, a, m in rows
    ]
    total = _distinct_groups(session, where, (yr,))
    return {"count": len(years), "years": years,
            "total": total, "truncated": total > len(years),
            "caveat": "Deduced from text, never confirmed."}


def corpus_facet_article_ids(
    session, *, article_ids: list[int], facet: str, value: str, files=None
) -> list[int]:
    """Article ids WITHIN the given corpus that carry a facet value — the DRILL that
    makes a facet co-equal with the text query (``entity`` name / ``place`` name /
    ``when`` year). The returned set is the corpus narrowed to that facet, in the
    corpus's own order (which may be FTS relevance). Cheap: an equality filter over an
    article_id-indexed mention table, never an article join. Returns ``[]`` for an empty
    corpus, a blank value, or an unknown facet."""
    if not article_ids or not value:
        return []
    if files is not None and files.spans_segments(article_ids) and facet in ("entity", "place", "when", "source", "language"):
        from src.analytics import corpus_files

        if facet == "source":
            try:
                int(value)
            except (TypeError, ValueError):
                return []
        found = corpus_files.facet_article_ids(session, files, files.readable(article_ids), facet, value)
        return [aid for aid in article_ids if aid in found]
    if facet == "entity":
        rows = (
            session.query(ArticleEntity.article_id)
            .filter(ArticleEntity.article_id.in_(article_ids), ArticleEntity.name == value)
            .distinct()
            .all()
        )
    elif facet == "place":
        rows = (
            session.query(ArticleMentionedPlace.article_id)
            .filter(
                ArticleMentionedPlace.article_id.in_(article_ids),
                ArticleMentionedPlace.name == value,
            )
            .distinct()
            .all()
        )
    elif facet == "when":
        yr = func.strftime("%Y", ArticleMentionedDate.mentioned_on)
        rows = (
            session.query(ArticleMentionedDate.article_id)
            .filter(
                ArticleMentionedDate.article_id.in_(article_ids),
                ArticleMentionedDate.status != "rejected",
                yr == str(value),
            )
            .distinct()
            .all()
        )
    elif facet == "source":
        # Corpus-source/language filter build (L5, 2026-07-20 ruling): the id-seeded-
        # corpus INTERSECT path -- ids ∩ source -> the narrowed window, never a clear.
        # Matched by Source.ID, not name -- Source.name carries no uniqueness
        # constraint (only Source.domain does), so a name lookup can collide across
        # two same-named sources; the chip already carries source_id (it's how
        # corpus_source_language_facets built the chip in the first place), so the
        # drill uses it directly and never re-resolves a name back to an id.
        try:
            sid = int(value)
        except (TypeError, ValueError):
            return []
        rows = (
            session.query(Article.id)
            .filter(Article.id.in_(article_ids), Article.source_id == sid)
            .all()
        )
    elif facet == "language":
        rows = (
            session.query(Article.id)
            .filter(Article.id.in_(article_ids), Article.language == value)
            .all()
        )
    else:
        return []
    found = {r[0] for r in rows}
    return [aid for aid in article_ids if aid in found]


def corpus_source_language_facets(session, *, article_ids: list[int], files=None) -> dict:
    """Sources + languages PRESENT in the given article-id corpus, with counts --
    powers the Articles-subtab facet controls (2026-07-20 ruling, item 3): a facet
    list of what the CURRENT corpus actually contains, not free text. Two column-
    projected group-bys over articles already in the corpus (never a full join);
    counts only, no ranking."""
    if not article_ids:
        return {"sources": [], "languages": []}
    merged_langs = None
    if files is not None and files.spans_segments(article_ids):
        from src.analytics import corpus_files

        by_src, by_lang = corpus_files.source_language_counts(session, files, files.readable(article_ids))
        src_rows = sorted(by_src.items(), key=lambda kv: (kv[0] is None, kv[0] or 0))
        merged_langs = sorted(by_lang.items(), key=lambda kv: str(kv[0]))
    else:
        src_rows = (
            session.query(Article.source_id, func.count(Article.id))
            .filter(Article.id.in_(article_ids))
            .group_by(Article.source_id)
            .all()
        )
    if not src_rows:
        return {"sources": [], "languages": []}
    src_ids = [sid for sid, _n in src_rows if sid is not None]
    names = dict(session.query(Source.id, Source.name).filter(Source.id.in_(src_ids))) if src_ids else {}
    domains = dict(session.query(Source.id, Source.domain).filter(Source.id.in_(src_ids))) if src_ids else {}
    sources = [
        {"source_id": sid, "name": names.get(sid, str(sid)), "domain": domains.get(sid), "n": int(n or 0)}
        for sid, n in sorted(src_rows, key=lambda kv: -kv[1])
        if sid is not None
    ]
    lang_rows = merged_langs if merged_langs is not None else (
        session.query(Article.language, func.count(Article.id))
        .filter(Article.id.in_(article_ids), Article.language.isnot(None))
        .group_by(Article.language)
        .all()
    )
    languages = [
        {"language": lang, "n": int(n or 0)}
        for lang, n in sorted(lang_rows, key=lambda kv: -kv[1])
        if lang
    ]
    return {"sources": sources, "languages": languages}


_ARTICLE_MAP_METHOD = (
    "Keywords of the selected article(s), sized by mention count, radiating "
    "from the most-mentioned term (deterministic, always outward)."
)
_SENTIMENT_CAVEAT = (
    "Tone is measured by VADER, an ENGLISH-lexicon method; scores for non-English "
    "articles are unreliable (see the English share). Counts only, never a verdict."
)


def corpus_sentiment(session, *, article_ids: list[int], files=None) -> dict:
    """Tone distribution across a GIVEN article set, from the STORED per-article
    VADER valence (Article.sentiment_score/label). VADER is English-lexicon based, so
    the ``english_scored`` share is returned and the caveat says non-English scores
    are unreliable. Counts only; tone is a measured word-valence, not a verdict."""
    from collections import Counter

    if not article_ids:
        return {"n_articles": 0, "n_scored": 0, "labels": {}, "mean_score": None,
                "english_scored": 0, **said("caveat", _SENTIMENT_CAVEAT)}
    if files is not None and files.spans_segments(article_ids):
        from src.analytics import corpus_files

        rows = corpus_files.sentiment_rows(session, files, files.readable(article_ids))
    else:
        rows = (
            session.query(Article.sentiment_label, Article.sentiment_score, Article.language)
            .filter(Article.id.in_(article_ids))
            .all()
        )
    labels: Counter = Counter()
    scores: list[float] = []
    english_scored = 0
    for label, score, lang in rows:
        if score is None:
            continue
        scores.append(float(score))
        labels[(label or "unlabeled").lower()] += 1
        if (lang or "").lower().startswith("en"):
            english_scored += 1
    n = len(scores)
    return {
        "n_articles": len(article_ids),
        "n_scored": n,
        "labels": dict(labels),
        "mean_score": round(sum(scores) / n, 3) if n else None,
        "english_scored": english_scored,
        **said("method", "Per-article VADER valence (stored at ingest), aggregated over the matched set."),
        **said("caveat", _SENTIMENT_CAVEAT),
    }


def _merged_source_rows(session, files, article_ids: list[int]) -> tuple[list[tuple], tuple]:
    """:func:`corpus_sources`' rows and its ``(sources, first, last)`` summary over every corpus file (R826 stage 4f): the
    per-source sums from each file, the catalogue fields from the shared file's ``sources`` (an article whose source row
    is gone is left out, as the single-file join leaves it). Ranked by articles, then source id."""
    from src.analytics import corpus_files

    spans = corpus_files.source_spans(session, files, files.readable(article_ids))
    meta: dict[int, tuple] = {}
    sids = sorted(spans)
    for j in range(0, len(sids), 500):
        for r in session.query(
            Source.id, Source.name, Source.domain, Source.country, Source.region, Source.language,
            Source.source_type, Source.tags,
        ).filter(Source.id.in_(sids[j : j + 500])):
            meta[int(r[0])] = tuple(r[1:])
    rows = []
    for sid in sorted((s for s in spans if s in meta), key=lambda s: (-spans[s][0], s)):
        n, tsum, tn, first, last = spans[sid]
        name, dom, country, region, language, stype, tags = meta[sid]
        avg = (tsum / tn) if tn and tsum is not None else None
        rows.append((name, dom, n, avg, first, last, country, region, language, stype, tags))
    kept = [spans[s] for s in spans if s in meta]
    firsts = [v[3] for v in kept if v[3] is not None]
    lasts = [v[4] for v in kept if v[4] is not None]
    return rows, (len(kept), min(firsts) if firsts else None, max(lasts) if lasts else None)


def corpus_sources(session, *, article_ids: list[int], limit: int = 40, files=None) -> dict:
    """How each SOURCE covers the matched set (the analysis window's source view):
    per source, the article VOLUME, mean VADER tone, and the TIMING span (first/last
    published) -- so different angles by volume/tone/timing are visible side by side.
    Counts + dates are exact; mean tone inherits the VADER English-only caveat. NO
    ranking, NO verdict -- presence here is coverage, not credibility.

    THE CATALOG FACTS RIDE ALONG (2026-09-09), and the reason is a correctness one
    rather than a saving. The Sources sub-tab used to merge them in on the client
    from ``GET /api/sources/?limit=1000`` -- a route whose ceiling IS 1000 against a
    3,618-row catalogue on the live fixture -- so a corpus source that happened to
    sort past the first page rendered "no catalog metadata on file", which is a
    positive claim about the catalogue rather than an admission that only part of it
    was read. This query ALREADY joins ``Source`` and groups by ``Source.id``, so the
    fields cost nothing extra and cannot be truncated: every source in the result is
    a source that was actually read. Two-class honesty is unchanged -- every field
    here is catalog/source-ASSERTED, never text-deduced."""
    if not article_ids:
        return {"count": 0, "sources": [], "sources_total": 0, "truncated": False,
                "corpus_first": None, "corpus_last": None, "sources_note": FEEDS_NOT_OUTLETS}
    merged = None
    if files is not None and files.spans_segments(article_ids):
        merged = _merged_source_rows(session, files, article_ids)
    rows = merged[0][:limit] if merged is not None else (
        session.query(
            Source.name, Source.domain,
            func.count(Article.id).label("n"),
            func.avg(Article.sentiment_score),
            func.min(Article.published_at),
            func.max(Article.published_at),
            Source.country, Source.region, Source.language, Source.source_type, Source.tags,
        )
        .join(Source, Source.id == Article.source_id)
        .filter(Article.id.in_(article_ids))
        .group_by(Source.id)
        .order_by(func.count(Article.id).desc())
        .limit(limit)
        .all()
    )
    sources = [
        {
            "name": name,
            "domain": dom,
            "articles": int(n or 0),
            "mean_tone": round(float(avg), 3) if avg is not None else None,
            "first": fp.isoformat() if fp else None,
            "last": lp.isoformat() if lp else None,
            # Catalog-asserted metadata. A key is present with a null/[] value when
            # the catalogue holds nothing for it -- "on file and empty" and "we never
            # looked" must not print as one thing, which is the defect this replaces.
            "country": country,
            "region": region,
            "language": language,
            "source_type": stype,
            "tags": [t.strip() for t in (tags or "").split(",") if t.strip()],
        }
        for name, dom, n, avg, fp, lp, country, region, language, stype, tags in rows
    ]
    # Row 395 (anti-capping): ``limit`` keeps the table readable, and it
    # is NOT the corpus. The number of sources the set holds, and its publication span,
    # are read over EVERY matched article on the same join -- so a table cut at 40 can
    # say "40 of 120 shown", and the span is the corpus's own rather than the span of
    # whichever sources happened to make the cut. One aggregate row, no content read.
    total_sources, corpus_first, corpus_last = merged[1] if merged is not None else (
        session.query(
            func.count(func.distinct(Article.source_id)),
            func.min(Article.published_at),
            func.max(Article.published_at),
        )
        .join(Source, Source.id == Article.source_id)
        .filter(Article.id.in_(article_ids))
        .one()
    )
    sources_total = int(total_sources or 0)
    return {
        "count": len(sources),
        "sources": sources,
        "sources_total": sources_total,
        "truncated": sources_total > len(sources),
        "corpus_first": corpus_first.isoformat() if corpus_first else None,
        "corpus_last": corpus_last.isoformat() if corpus_last else None,
        # The total counts FEEDS (rows of the sources list, the unit the table lists), never
        # outlets: the sentence travels with it so the line that shows it can say so (R146 (b)).
        "sources_note": FEEDS_NOT_OUTLETS,
        "method": "Matched articles grouped by source: exact volume + publication span; mean tone is VADER.",
        "caveat": (
            "Volume and timing are exact counts; mean tone is VADER (English-lexicon, "
            "unreliable for non-English). No ranking and no verdict -- coverage, not credibility."
        ),
    }


def unlocated_language_breakdown(session) -> dict[str, int]:
    """``{language_code_or_"": count}`` — the per-LANGUAGE donut of the UNLOCATED articles
    (their source has no catalogued country). Column-projected (``Article.language`` + a
    COUNT over the indexed ``source_id`` join); never decrypts article content. Shared by
    the live :func:`source_country_counts` and the D4 map serve so both compute it identically
    (the rollup does not persist this breakdown). ``""`` = no/unknown language. No score."""
    rows = (
        session.query(Article.language, func.count(Article.id))
        .join(Source, Article.source_id == Source.id)
        .filter((Source.country.is_(None)) | (func.trim(Source.country) == ""), not_counted(Article.id))  # R831
        .group_by(Article.language)
        .all()
    )
    out: dict[str, int] = {}
    for lang, n in rows:
        key = (lang or "").strip().lower()
        out[key] = out.get(key, 0) + int(n or 0)
    return out


#: Over this many articles left out, their mentions are filtered row by row rather than counted apart and taken off.
_LEFT_OUT_APART_MAX = 20_000


def _mentions_by_country(session) -> list[tuple[str | None, int]]:
    """Keyword MENTIONS per source-country (``KeywordMentionRead.country`` is the denormalised SOURCE country), of the articles counted.

    ``ix_mention_country`` alone counts every mention; the few of the articles left out (R831) are counted apart and taken off.
    Asking of each mention whether its article is counted needs its row, which the index does not hold: one look into the largest
    table there is per mention, 45 s for 23 million of them (row 1535).
    """
    from src.analytics.quarantine_scope import not_counted_article_ids

    left_out = sorted(not_counted_article_ids(session))
    every = session.query(KeywordMentionRead.country, func.count()).group_by(KeywordMentionRead.country)
    if len(left_out) > _LEFT_OUT_APART_MAX:
        return [(cc, int(n)) for cc, n in every.filter(not_counted(KeywordMentionRead.article_id))]
    counts: dict[str | None, int] = {}
    for cc, n in every:  # grouped by what is stored, read back in one form: two spellings of a country are two rows of it
        counts[cc] = counts.get(cc, 0) + int(n)
    for chunk in _chunked(left_out):
        for cc, n in every.filter(KeywordMentionRead.article_id.in_(chunk)):
            counts[cc] = counts.get(cc, 0) - int(n)
    return [(cc, n) for cc, n in counts.items() if n > 0]


def source_country_counts(session) -> dict:
    """Per-country choropleth measures (ooMap), keyed by the source's catalogued
    country (ISO-2): the count of SOURCES, the ARTICLES collected from them, the
    KEYWORD MENTIONS in those articles, and the mean article TONE.

    Counts only, NO score. Sources without a country go into an ``unlocated``
    bucket and are NEVER guessed onto the map. The country is whatever the
    catalogue/operator asserted on the source -- this surfaces real catalogue
    skew (the de-US-centring lens), it does not correct it. Mean tone is VADER
    (English-lexicon only): ``sentiment`` is the average over the SCORED subset
    and ``sentiment_n`` is how many articles that was -- so a country with no
    English articles honestly reports ``sentiment=None`` (no data), never zero.
    """
    src_rows = (
        session.query(Source.country, func.count(Source.id))
        .group_by(Source.country)
        .all()
    )
    # Articles + mean tone per source-country in ONE scan. avg() ignores NULL
    # scores; count(sentiment_score) is the scored (English) subset size.
    art_rows = (
        session.query(
            Source.country,
            func.count(Article.id),
            func.avg(Article.sentiment_score),
            func.count(Article.sentiment_score),
        )
        .join(Article, Article.source_id == Source.id)
        .filter(not_counted(Article.id))  # R831: sources are counted whole; their articles and mentions take the slice
        .group_by(Source.country)
        .all()
    )
    kw_rows = _mentions_by_country(session)
    arts: dict[str, dict] = {}
    for cc, n, tone, tone_n in art_rows:
        arts[(cc or "").strip().lower()] = {
            "articles": int(n or 0),
            "sentiment": round(float(tone), 3) if tone is not None else None,
            "sentiment_n": int(tone_n or 0),
        }
    kws: dict[str, int] = {}
    for cc, n in kw_rows:  # one country, however it is spelled
        code = (cc or "").strip().lower()
        kws[code] = kws.get(code, 0) + int(n or 0)
    # Per-LANGUAGE breakdown of the UNLOCATED articles (source has no country) — the
    # donut for the Library world map (field remark 10: "all 'no country' articles shown
    # with a circular graph with per-language quantity"). Shared with the D4 map serve so
    # a served response is byte-identical here (the rollup does not persist this breakdown).
    unloc_by_language = unlocated_language_breakdown(session)

    by_country: list[dict] = []
    unlocated_sources = 0
    total_sources = 0
    for cc, n in src_rows:
        n = int(n or 0)
        total_sources += n
        code = (cc or "").strip().lower()
        if not code:
            unlocated_sources += n
            continue
        a = arts.get(code, {})
        by_country.append(
            {
                "country": code,
                "sources": n,
                "articles": a.get("articles", 0),
                "keywords": kws.get(code, 0),
                "sentiment": a.get("sentiment"),
                "sentiment_n": a.get("sentiment_n", 0),
            }
        )

    by_country.sort(key=lambda r: (-r["sources"], r["country"]))
    return {
        "by_country": by_country,
        "unlocated": {
            "sources": unlocated_sources,
            "articles": arts.get("", {}).get("articles", 0),
            "keywords": kws.get("", 0),
            # {language_code_or_"": count} — the donut (remark 10). "" = no/unknown language.
            "by_language": unloc_by_language,
        },
        "total_sources": total_sources,
        "total_articles": sum(v.get("articles", 0) for v in arts.values()),
    }


_SERVER_LOC_METHOD = (
    "Captured server IPs (the address we connected to at fetch) geolocated OFFLINE against "
    "a dated CC-licensed country DB; coordinates are a country stand-in point. Counts only, "
    "no score."
)
_SERVER_LOC_CAVEAT = (
    "Server location is OUR vantage point -- usually a CDN edge / anycast host, NOT proof of "
    "the publisher's origin; approximate; dated offline DB; unavailable over Tor. IP/host "
    "clustering (many distinct sources on one address) is a shape to investigate, never a verdict."
)


def server_locations(session) -> dict:
    """Aggregate CAPTURED server IPs (Slice 6a) geolocated OFFLINE (Slice 6b) for the
    ooMap "server location" layer (Slice 6c). Per-country counts + IP/host CLUSTERING +
    honest unavailable buckets.

    Reads only the small ``server_ip`` / ``server_ip_reason`` / ``source_id`` columns
    (no article body decrypt); geolocation is per DISTINCT IP (cached) -- bounded. Counts
    only, NO score. Clustering = IPs shared by 2+ DISTINCT OUTLETS (the network-layer
    cousin of source-laundering); surfaced as a shape to investigate, never a verdict.
    """
    from src.geo import ip_geo

    rows = (
        session.query(
            Article.server_ip,
            Article.server_ip_reason,
            Article.source_id,
            func.count(Article.id),
        )
        .filter(not_counted(Article.id))  # R831
        .group_by(Article.server_ip, Article.server_ip_reason, Article.source_id)
        .all()
    )
    from src.database.outlet import OutletMap

    outlets = OutletMap(session)  # two feeds of one site on one host are one outlet, not a shared-hosting shape
    names = {outlets.key(sid): outlets.label(sid, nm) for sid, nm in session.query(Source.id, Source.name)}

    by_country: dict[str, dict] = {}
    ip_sources: dict[str, set] = {}
    ip_articles: dict[str, int] = {}
    geo_cache: dict[str, dict] = {}
    unavailable = {"tor_or_proxy": 0, "not_captured": 0, "unknown_ip": 0}

    for ip, reason, sid, cnt in rows:
        cnt = int(cnt or 0)
        if not ip:
            r = (reason or "").lower()
            if "tor" in r or "proxy" in r:
                unavailable["tor_or_proxy"] += cnt
            else:
                unavailable["not_captured"] += cnt
            continue
        g = geo_cache.get(ip)
        if g is None:
            g = ip_geo.lookup(ip)
            geo_cache[ip] = g
        ip_sources.setdefault(ip, set()).add(outlets.key(sid))
        ip_articles[ip] = ip_articles.get(ip, 0) + cnt
        cc = g.get("country")
        if g.get("level") == "unavailable" or not cc:
            unavailable["unknown_ip"] += cnt
            continue
        b = by_country.setdefault(
            cc, {"articles": 0, "ips": set(), "sources": set(),
                 "lat": g.get("lat"), "lon": g.get("lon"), "level": g.get("level")}
        )
        b["articles"] += cnt
        b["ips"].add(ip)
        b["sources"].add(outlets.key(sid))

    # Sort the underlying (typed) data, then build the display dicts -- so the sort key
    # is a plain int, not a heterogeneous dict-value union.
    ordered_countries = sorted(by_country.items(), key=lambda kv: -int(kv[1]["articles"]))
    countries = [
        {
            "country": cc,
            "lat": b["lat"],
            "lon": b["lon"],
            "level": b["level"],
            "articles": b["articles"],
            "distinct_ips": len(b["ips"]),
            "distinct_sources": len(b["sources"]),
        }
        for cc, b in ordered_countries
    ]
    shared = sorted(
        ((ip, srcs) for ip, srcs in ip_sources.items() if len(srcs) >= 2),
        key=lambda t: -len(t[1]),  # shared by 2+ DISTINCT sources -> a shape to investigate
    )[:50]
    clusters = [
        {
            "ip": ip,
            "distinct_sources": len(srcs),
            "articles": ip_articles.get(ip, 0),
            "country": (geo_cache.get(ip) or {}).get("country"),
            "sources": [names.get(s) for s in list(srcs)[:20] if names.get(s)],
        }
        for ip, srcs in shared
    ]

    return {
        "countries": countries,
        "clusters": clusters,
        "unavailable": unavailable,
        "distinct_ips": len(ip_sources),
        "db_vintage": ip_geo.db_vintage(),
        "attribution": ip_geo.ATTRIBUTION,
        "method": _SERVER_LOC_METHOD,
        "caveat": _SERVER_LOC_CAVEAT,
    }


_SOURCE_IP_METHOD = (
    "Distinct server_ip values observed across this source's articles, captured at "
    "fetch time (web + newsletter sender-IP) -- an aggregation over the existing "
    "Article.server_ip/ip_observed_at columns (Slice 6a/6b), no new capture. First/"
    "last seen are the earliest/latest capture among that IP's articles; country is "
    "the same offline CC-licensed geolocation the world map's Server IPs layer uses."
)
_SOURCE_IP_CAVEAT = (
    "Observed server IP is OUR vantage point at fetch time -- often a CDN edge / "
    "anycast host / IP rotation, NOT proof of the publisher's origin. A source "
    "showing several distinct IPs over time is the EXPECTED shape (CDN/rotation), "
    "never a claim of anything unusual. A Tor-fetched article yields no IP by "
    "design (the socket is the proxy, never a guess). Counts only, no score."
)


def source_observed_ips(session, source_id: int) -> dict:
    """Per-SOURCE aggregation of the already-captured server IPs (SOURCE IPs ruling,
    2026-07-20, ask 2): distinct observed IPs + first/last seen + each IP's
    geolocated country. An aggregation over the existing ``Article.server_ip`` /
    ``ip_observed_at`` / ``server_ip_reason`` columns -- the per-source-keyed
    counterpart of :func:`server_locations` (which aggregates the same columns by
    COUNTRY). The per-article observation model already yields multiple IPs per
    source over time (CDN edges, rotation); that is disclosed data, never a verdict.
    """
    from src.geo import ip_geo

    rows = (
        session.query(Article.server_ip, Article.server_ip_reason, Article.ip_observed_at)
        .filter(Article.source_id == source_id)
        .all()
    )
    by_ip: dict[str, dict] = {}
    unavailable = {"tor_or_proxy": 0, "not_captured": 0}
    total = 0
    for ip, reason, observed_at in rows:
        total += 1
        if not ip:
            r = (reason or "").lower()
            if "tor" in r or "proxy" in r:
                unavailable["tor_or_proxy"] += 1
            else:
                unavailable["not_captured"] += 1
            continue
        b = by_ip.setdefault(
            ip, {"articles": 0, "first_seen": observed_at, "last_seen": observed_at}
        )
        b["articles"] += 1
        if observed_at is not None:
            if b["first_seen"] is None or observed_at < b["first_seen"]:
                b["first_seen"] = observed_at
            if b["last_seen"] is None or observed_at > b["last_seen"]:
                b["last_seen"] = observed_at

    ips = []
    for ip, b in sorted(by_ip.items(), key=lambda kv: -kv[1]["articles"]):
        g = ip_geo.lookup(ip)
        ips.append(
            {
                "ip": ip,
                "articles": b["articles"],
                "first_seen": b["first_seen"].isoformat() if b["first_seen"] else None,
                "last_seen": b["last_seen"].isoformat() if b["last_seen"] else None,
                "country": g.get("country"),
                "level": g.get("level"),
            }
        )

    return {
        "source_id": source_id,
        "distinct_ips": len(ips),
        "ips": ips,
        "unavailable": unavailable,
        "total_articles": total,
        "db_vintage": ip_geo.db_vintage(),
        "attribution": ip_geo.ATTRIBUTION,
        "method": _SOURCE_IP_METHOD,
        "caveat": _SOURCE_IP_CAVEAT,
    }


_COORD_METHOD = (
    "Near-duplicate clustering (MinHash + LSH, estimated Jaccard >= 0.7) within the "
    "matched set; independence is measured by DISTINCT SOURCES, never article count."
)
_COORD_CAVEAT = (
    "Structural near-duplication: articles sharing near-identical text count as ONE voice, "
    "not independent confirmation. This is NOT proof of collusion, and the absence of a "
    "flag is not the absence of coordination. Counts only, no score."
)


def corpus_coordination(
    session, *, article_ids: list[int], threshold: float = 0.7, min_members: int = 2, files=None
) -> dict:
    """Near-duplicate clusters WITHIN the matched set -- "N near-identical copies across M
    sources = effectively one voice" (the anti-false-triangulation surface, ruled ambient
    in the analysis window). Reuses the MinHash+LSH clusterer; independence
    is the count of DISTINCT OUTLETS in a cluster (a single outlet repeating itself, through one feed or
    several, is one voice, flagged as such, not co-publication). Counts only, NO score; the honesty caveat
    travels with the data."""
    if not article_ids:
        return {"clusters": [], "n_articles": 0, "n_clusters": 0,
                "method": _COORD_METHOD, "caveat": _COORD_CAVEAT}
    # (id, title, text, source_id, source name, source domain, url, published_at) for each article that has a source
    rows: list[tuple] = []
    if files is not None and files.spans_segments(article_ids):
        # R826 stage 4f part 3b: each article's text is read in its own file; its source row from the shared file.
        from src.analytics.corpus_files import article_texts

        texts = article_texts(session, files, article_ids)
        sids = sorted({int(r["source_id"]) for r in texts if r.get("source_id") is not None})
        src_rows: dict[int, tuple] = {}
        for i in range(0, len(sids), 900):
            for sid, sname, sdom in session.query(Source.id, Source.name, Source.domain).filter(
                Source.id.in_(sids[i : i + 900])
            ):
                src_rows[int(sid)] = (sname, sdom)
        for r in texts:
            sid = r.get("source_id")
            if sid is None or int(sid) not in src_rows:
                continue  # the inner join of the single-file path below leaves an article without a source row out
            sname, sdom = src_rows[int(sid)]
            rows.append((int(r["id"]), r.get("title"), r["text"], int(sid), sname, sdom, r.get("url"), r.get("published_at")))
    else:
        for a, sname, sdom in (
            session.query(Article, Source.name, Source.domain)
            .join(Source, Source.id == Article.source_id)
            .filter(Article.id.in_(article_ids))
            .all()
        ):
            rows.append((a.id, a.title, a.get_content(), a.source_id, sname, sdom, a.url, a.published_at))
    from src.database.outlet import OutletMap

    outlets = OutletMap(session)  # a voice is an OUTLET: one site's several feeds are one (row J, R146)
    docs: dict[str, str] = {}
    meta: dict[str, dict] = {}
    outlet_of: dict[int, str] = {}
    for aid, title, text, sid, sname, sdom, url, published in rows:
        docs[str(aid)] = ((title or "") + "\n" + (text or "")).strip()
        outlet_of[aid] = outlets.key(sid, sdom)
        meta[str(aid)] = {
            "id": aid, "title": title, "source": outlets.label(sid, sname, sdom) or "?",
            "domain": sdom, "url": url,
            "published_at": published.isoformat() if published else None,
        }
    from src.signals.near_dup import near_duplicate_clusters

    res = near_duplicate_clusters(docs, threshold=threshold)
    clusters: list[dict] = []
    for c in res.clusters:
        members = [meta[m] for m in c.members if m in meta]
        if len(members) < min_members:
            continue
        by_outlet = {outlet_of[m["id"]]: m["source"] for m in members}
        srcs = sorted(by_outlet.values())
        clusters.append({
            "representative": int(c.representative),
            "size": len(members),
            "article_ids": [m["id"] for m in members],
            "members": members,
            "distinct_sources": len(by_outlet),
            "sources": srcs,
            "avg_similarity": round(c.avg_similarity, 3),
            "single_source": len(by_outlet) <= 1,
        })
    clusters.sort(key=lambda x: (-x["size"], -x["distinct_sources"]))
    return {
        "clusters": clusters, "n_articles": len(docs), "n_clusters": len(clusters),
        "method": _COORD_METHOD, "caveat": _COORD_CAVEAT,
    }


def _growth_of(recent: int, expected: float) -> tuple[float, bool]:
    """The defined ratio, and whether it actually IS one.

    ``expected < 1`` means the prior rate scaled to this window comes to less than a
    single mention, so there is no denominator worth dividing by and the recent count
    is reported in its place. That substitution is a SENTINEL, not a measurement, and
    it has to be distinguishable from a real ratio by something other than
    re-deriving it — a consumer that cannot tell them apart prints the count as a
    multiple. One did: a field edition rendered 5,701 mentions against a prior of 4
    as "x5701.0 vs the prior period", and 19 of its 20 rows were the same sentinel,
    which also collapsed the section's ordering to raw volume and buried the single
    row that had a measurable baseline in 14th place.

    The threshold is on ``expected``, not on ``prior``: at a 7-day window over a
    30-day baseline any prior of 4 or fewer lands here, so "new term" understates
    how often this fires.
    """
    if expected >= 1:
        return recent / expected, True
    return float(recent), False


def _rising_in_rank_order(recent, prior, *, min_recent, baseline_days, window_days, want):
    """Yield ``(kid, recent, prior, expected, growth, is_ratio)`` in rank order, lazily.

    The order is exactly ``sorted(every keyword, key=(-growth, -recent))`` with a stable tie
    (the order ``recent`` holds them), which is what the loop here used to build by putting a
    six-field tuple for EVERY keyword in one list and sorting it. On a corpus with millions of
    keywords over the floor that list was the allocation burst the 2026-09-30 diagnostics
    caught (2.2 M blocks, one instance killed). The caller only needs the first ``want`` that
    survive its filters, so this ranks a bounded chunk at a time (``heapq.nsmallest``, which is
    documented as equal to ``sorted(...)[:n]``) and asks for a bigger one only when the filters
    (hidden words, a kind) consumed the chunk. ``want`` is the caller's own headroom, not a cap.
    """
    import heapq

    def keyed():
        for idx, (kid, rc) in enumerate(recent.items()):
            rc = int(rc or 0)
            if rc < min_recent:
                continue
            pc = int(prior.get(kid, 0) or 0)
            expected = (pc / baseline_days) * window_days
            growth, is_ratio = _growth_of(rc, expected)
            g = round(growth, 2)
            yield (-g, -rc, idx, kid, pc, round(expected, 2), is_ratio)

    # How many keywords are over the floor: a chunk that has grown to a quarter of them is
    # no cheaper than ranking them all once, and a heap that size is DEARER than the list it
    # replaces (a tuple and its tiebreaker per entry, rescanned each pass). So when the
    # filters keep consuming chunks (a rare kind, thousands of hidden words) the last step is
    # one full sort. That is NOT the old cost: each earlier chunk pass re-scans every keyword
    # before the sort (measured by the coordinator's check on 400,000 keywords over the floor,
    # a caller that consumes every row: 3.51 s against 0.67 s for the old build-and-sort, with
    # no memory win). It is the rare-``kind`` case, where the caller's own per-row lookups cost
    # far more than the ranking; the common case (the first chunk is enough) is faster and far
    # smaller.
    over_floor = sum(1 for rc in recent.values() if int(rc or 0) >= min_recent)
    done = 0
    chunk = max(int(want) * 2, 64)
    while True:
        if chunk * 4 >= over_floor:
            for ng, nrc, _idx, kid, pc, expected, is_ratio in sorted(keyed())[done:]:
                yield kid, -nrc, pc, expected, -ng, is_ratio
            return
        ranked = heapq.nsmallest(chunk, keyed())
        for ng, nrc, _idx, kid, pc, expected, is_ratio in ranked[done:]:
            yield kid, -nrc, pc, expected, -ng, is_ratio
        if len(ranked) < chunk:
            return  # every keyword over the floor has been offered
        done = len(ranked)
        chunk *= 4


def trending(
    session,
    *,
    window_days: int = 7,
    baseline_days: int = 30,
    country: str | None = None,
    kind: str | None = None,
    limit: int = 20,
    min_recent: int = 3,
    target_lang: str | None = None,
    end: date | None = None,
    read_deadline: float | None = None,
) -> dict:
    """Rising keywords: recent volume vs the prior-period rate (a defined ratio).

    ``growth`` = recent_count / expected, where expected = (prior_count /
    baseline_days) * window_days. Where ``expected`` falls below 1 there is nothing
    to divide by, so ``growth`` carries the recent count instead and
    ``growth_is_ratio`` is False — see :func:`_growth_of`. This is a transparent
    ratio, not a significance test.

    WINDOW WIDTH (fixed 2026-07-31): the recent window is exactly ``window_days``
    days ENDING TODAY INCLUSIVE -- ``[today - (window_days - 1), today]`` -- and the
    baseline is the ``baseline_days`` days immediately preceding it. Previously
    ``w_start`` was ``today - window_days``, so the recent window spanned
    ``window_days + 1`` days while ``expected`` normalised the prior rate to
    ``window_days``, inflating every ``growth`` by (N+1)/N -- 2x on the shipped
    ("24h", 1, 7) preset, and drifting through the day because today is partial.
    The same ``+1`` shape in ``supergroup_rising``/``concentration`` CANCELS there
    (both are same-window share tests, so it appears in numerator and denominator);
    it does not cancel here, because ``expected`` is a rate scaled by a nominal
    width. ``tests/test_trending_window_width.py`` pins the width so a future edit
    cannot reintroduce the drift.

    ``observed_on`` is a DATE, so the final day is whatever has been observed so far
    today -- a partial bucket, not a rolling 24 hours.

    ``end`` (EXCLUSIVE upper bound, additive 2026-08-01) anchors the comparison to a
    CLOSED period instead of to today, which is what makes a result reproducible: with
    the default ``None`` the window ends after today, so re-running tomorrow answers a
    different question, and a period that has already closed cannot be asked about at
    all. The recent window is ``[end - window_days, end)`` and the baseline is the
    ``baseline_days`` immediately before it, both half-open, so consecutive periods
    tile with no gap and no double-counted boundary day.

    Only ``end`` is offered, never a ``start``/``end`` pair: the width already lives in
    ``window_days``, and a pair could disagree with it. That disagreement is exactly
    the defect fixed on 2026-07-31 (a window one day wider than its own
    normalisation), so the API is shaped to make it unrepresentable.

    ``read_deadline`` (a ``time.monotonic()`` instant) bounds the LIVE scan only: a read that has not finished by
    then raises :class:`src.database.query.ReadBudgetExceeded` (the rollup path is a handful of summed rows and
    needs no bound). ``None`` (the default) is the unbounded read of before.
    """
    # The recent window's EXCLUSIVE upper bound. Default: the end of today, so the
    # window is the N days ending today inclusive -- byte-identical to before ``end``
    # existed (today + 1 - N == today - (N - 1)).
    # (named w_end, not hi, so it cannot be confused with _counts's own `hi` parameter)
    w_end = (date.today() + timedelta(days=1)) if end is None else end
    w_start = w_end - timedelta(days=window_days)
    b_start = w_start - timedelta(days=baseline_days)

    def _counts(lo, hi, keep):
        """``(kept, groups)``: ``{keyword_id: SUM(count)}`` for the keywords ``keep``
        accepts, and how many keywords had any mention in ``[lo, hi)``.

        ``dict(query.all())`` held every keyword of both windows at once, which grows
        with the keyword count (millions on a field corpus). Only the keywords the
        scoring loop below reads are kept, in the order the query returns them, so the
        answer is unchanged. It is read as many short statements, one day of one key
        range each (``windowed_group_counts``), so no reader stays open for the minutes a
        single GROUP BY over a field corpus took and a checkpoint can pass between them."""
        from src.database.query import windowed_group_counts

        return windowed_group_counts(
            session,
            key=KeywordMentionRead.keyword_id,
            day=KeywordMentionRead.observed_on,
            rowid=KeywordMentionRead.id,
            value=func.sum(KeywordMentionRead.count),
            lo=lo,
            hi=hi,
            keep=keep,
            # R101: a quarantined article's mentions are left out, as the rollup and the counters leave them out.
            where=(not_counted(KeywordMentionRead.article_id),)
            + ((KeywordMentionRead.country == country.lower(),) if country else ()),
            deadline=read_deadline,
        )

    # Opt-in rollup serve: sum the in-memory keyword_daily rollup for the two windows
    # instead of scanning keyword_mentions (the freeze). Time-window only — never per-country
    # (the rollup has no country dim). Ranges match _counts's half-open [lo, hi): the rollup
    # is INCLUSIVE [lo, hi-1day]. Mentions are exact, so the scored output is byte-identical.
    # Any miss (not opted in / not built / error) -> None -> the live _counts below.
    _served = False
    if not country:
        from src.analytics import rollup_serve

        # Only what the scoring loop reads (row 1484): every keyword of both windows was a gigabyte at 700,000 articles.
        _rows = rollup_serve.growth_counts(
            session, lo=w_start, hi=w_end - timedelta(days=1), base_lo=b_start, base_hi=w_start - timedelta(days=1), min_recent=min_recent)
        if _rows is not None:
            (recent, prior, recent_keywords), _served = _rows, True
    # R623/R625: then the per-day counts kept in the database (src/analytics/day_counts.py), exact by
    # construction (the window's stale days are read live); also time-window only. Any miss -> live.
    _served_days = False
    if not country and not _served:
        from src.analytics import day_counts

        # Only the keywords the scoring loop reads are held (the live ``_counts`` below keeps the same two
        # filters): every keyword of both windows at once was the 2026-12-16 out-of-memory kill on a field corpus.
        _rk = day_counts.windowed_kept_counts(
            session, lo=w_start, hi=w_end - timedelta(days=1), deadline=read_deadline,
            keep=lambda _kid, rc: int(rc or 0) >= min_recent,
        )
        _pk = (
            None if _rk is None
            else day_counts.windowed_kept_counts(
                session, lo=b_start, hi=w_start - timedelta(days=1), deadline=read_deadline,
                keep=lambda kid, _pc: kid in _rk[0],
            )
        )
        if _rk is not None and _pk is not None:
            recent, prior, _served, _served_days = _rk[0], _pk[0], True, True
            recent_keywords = _rk[1]
    if not _served:
        # The loop below skips a keyword under ``min_recent`` before reading anything
        # else about it, and reads a prior count only for a keyword it kept.
        recent, recent_keywords = _counts(
            w_start, w_end, lambda _kid, rc: int(rc or 0) >= min_recent
        )
        prior, _ = _counts(b_start, w_start, lambda kid, _pc: kid in recent)

    is_hidden = _hidden_predicate()
    cap = limit * 4  # headroom so ring members below `limit` still merge
    cand = []
    stored_lang: dict[str, str | None] = {}
    for kid, rc, pc, expected, growth, is_ratio in _rising_in_rank_order(
        recent, prior, min_recent=min_recent, baseline_days=baseline_days, window_days=window_days, want=cap
    ):
        kw = session.get(Keyword, kid)
        if kw is None or (kind and kind_of(kw) != kind) or is_hidden(kw.normalized_term):
            continue
        stored_lang[kw.normalized_term] = kw.language
        cand.append(
            {
                "term": kw.term,
                "normalized": kw.normalized_term,
                "kind": kind_of(kw),
                "language": kw.language,
                "recent": rc,
                "prior": pc,
                "expected": expected,
                "growth": growth,
                "growth_is_ratio": is_ratio,
            }
        )
        if len(cand) >= cap:
            break

    # Layer cross-language rings: sum recent/prior across members, then recompute
    # expected & growth from the totals (the same defined ratio, not a re-fit).
    from src.analytics import equivalence

    lang_of = _ring_lang_of(session, stored_lang)
    out: list[dict] = []
    ringed = False
    for gk, payload in equivalence.group_rows(cand, lang_of=lang_of):
        if gk == "solo":
            out.append(payload)
            continue
        ring_id, members = payload
        meta = equivalence.ring_meta(ring_id)
        rc = sum(int(m["recent"]) for m in members)
        pc = sum(int(m["prior"]) for m in members)
        exp = (pc / baseline_days) * window_days
        ring_growth, ring_is_ratio = _growth_of(rc, exp)
        lead = max(members, key=lambda m: m["recent"])
        row = {
            "term": meta.label if meta else ring_id,
            "normalized": f"ring:{ring_id}",
            "kind": lead["kind"],
            "recent": rc,
            "prior": pc,
            "expected": round(exp, 2),
            "growth": round(ring_growth, 2),
            "growth_is_ratio": ring_is_ratio,
            "ring_id": ring_id,
            "language_breakdown": {(lang_of(m["normalized"]) or "?"): int(m["recent"]) for m in members},
            "members": [
                {"term": m["term"], "normalized": m["normalized"],
                 "language": lang_of(m["normalized"]) or "?", "recent": int(m["recent"])}
                for m in members
            ],
        }
        if meta and meta.note:
            row["ring_note"] = meta.note
        out.append(row)
        ringed = True
    out.sort(key=lambda t: (-t["growth"], -t["recent"]))
    out = out[:limit]
    _annotate_translations(
        out, target_lang, stored_lang, _tentative_for(session, out, target_lang)
    )
    # Counted over the SAME recent window the row's own number is (M12).
    annotate_label_languages(
        session, out, target_lang, start=w_start, end=w_end, days=window_days, country=country
    )
    res: dict[str, Any] = {
        "count": len(out),
        "window_days": window_days,
        "baseline_days": baseline_days,
        "country": country,
        "kind": kind,
        "terms": out,
        # Multiple-comparisons honesty (evidence-tiered cards): how many
        # candidates were screened to surface these winners — with many terms
        # scanned, some ratios will be high by chance (winner's curse).
        "scanned": sum(1 for _rc in recent.values() if int(_rc or 0) >= min_recent),
        "keywords_with_recent_mentions": recent_keywords,
        "method": "recent volume vs prior-period rate (ratio, not a significance test)",
    }
    if _served_days:  # disclose the served source (honesty by construction)
        from src.analytics import day_counts

        res["basis"] = day_counts.basis(session)
    elif _served:  # disclose the served source + as-of (honesty by construction)
        from src.analytics import rollup_serve

        res["basis"] = rollup_serve.basis(window_days)
    if ringed:
        res["rings_merged"] = True
        res["caveat"] = _RING_CAVEAT
    return res


# Preset windows for the Insights "Trends" view (maintainer-ruled 2026-06-16):
# rising keywords across past 24h · past week · past month, side by side. Each
# carries its own prior-period baseline (a longer look-back for the longer window).
_TREND_WINDOWS: tuple[tuple[str, int, int], ...] = (
    ("24h", 1, 7),    # 1-day window vs the prior 7 days
    ("7d", 7, 30),    # 1-week window vs the prior 30 days
    ("30d", 30, 90),  # 1-month window vs the prior 90 days
)


def _window_daily_series(
    session, term: str, *, days: int, country: str | None = None, today: date | None = None
) -> list[dict]:
    """Daily mention-count series for ``term`` over the last ``days`` days.

    The same read as :func:`trend` (bucket="day", :func:`_keyword_points`), so the numbers match the
    existing trend chart exactly, over this window's days ``[today - days, today]`` alone: a common word's
    whole history was read, and its articles counted, for each of Home's sparklines (row 1535). Counts only,
    no interpolation: only days that carry mentions appear (zero-count days are omitted, as :func:`trend` does).

    ``today`` is injectable so a caller can slice the series and describe its axis
    (``supergroup_stats.series_window``) against ONE date. Two unsynchronised calls
    to ``date.today()`` either side of midnight describe different windows, and the
    chart would then be drawn on an axis its own points do not belong to.
    """
    today = today or date.today()
    kw = resolve_keyword(session, term, exact=True)
    if kw is None:
        return []
    return _keyword_points(session, kw.id, bucket="day", country=country, lo=today - timedelta(days=days), hi=today)


#: The most (keyword, article) pairs one trending window's undated read may return before its cards say "not counted".
_TRENDING_UNDATED_PAIR_CAP = 50000


def annotate_trending_undated(session, out: dict, *, country: str | None = None) -> dict:
    """Row 459 (R853, condition 4): each trending card that carries a ``series`` gains an ``undated`` block, counted over
    exactly what its sparkline draws: the same keyword (each member of a ring), the same ``series_window`` days, the same
    country and R101/R830 slice as :func:`_window_daily_series`. The card marks itself whenever ``n`` is above 0, so a
    rise that includes articles drawn at their collection date is never shown as a trend without the mark. One read per
    window serves every card on it. Mutates and returns ``out``; a window without ``series_window`` is left as it is."""
    from src.analytics.undated import (
        KIND_COLLECTION,
        block_for_undated_set,
        not_counted_block,
        undated_pairs,
    )

    if not isinstance(out, dict):
        return out
    for window in out.get("windows") or []:
        sw = window.get("series_window") or {}
        try:
            lo, hi = date.fromisoformat(sw["start"]), date.fromisoformat(sw["end"])
        except (KeyError, TypeError, ValueError):
            continue
        carded = [t for t in window.get("terms") or [] if "series" in t]
        if not carded:
            continue
        term_ids: list[list[int]] = []
        for t in carded:
            forms = [m.get("normalized") for m in t.get("members", [])] if t.get("ring_id") else [t.get("normalized")]
            ids: list[int] = []
            for form in forms:
                kw = resolve_keyword(session, form, exact=True) if form else None
                if kw is not None:
                    ids.append(int(kw.id))
            term_ids.append(ids)
        every = sorted({i for ids in term_ids for i in ids})
        pairs = None
        if every and len(every) <= _IN_CHUNK:
            sel = select(KeywordMentionRead.keyword_id, KeywordMentionRead.article_id).where(
                KeywordMentionRead.keyword_id.in_(every),
                KeywordMentionRead.observed_on.isnot(None),
                KeywordMentionRead.observed_on >= lo,
                KeywordMentionRead.observed_on <= hi,
                not_counted(KeywordMentionRead.article_id),  # R101 / R830, as the series
            )
            if country:
                sel = sel.where(KeywordMentionRead.country == country.lower())
            pairs = undated_pairs(session, sel, limit=_TRENDING_UNDATED_PAIR_CAP)
        elif not every:
            pairs = []
        by_kw: dict[int, set[int]] = {}
        for kid, aid in pairs or []:
            by_kw.setdefault(kid, set()).add(aid)
        for t, ids in zip(carded, term_ids, strict=True):
            if pairs is None:
                t["undated"] = not_counted_block(KIND_COLLECTION)
                continue
            found: set[int] = set()
            for kid in ids:
                found |= by_kw.get(kid, set())
            t["undated"] = block_for_undated_set(session, KIND_COLLECTION, found)
    return out


def _merge_daily_series(serieses) -> list[dict]:
    """Sum several ``[{date, count}]`` series by date (for a cross-language ring)."""
    agg: dict[str, int] = {}
    for s in serieses:
        for p in s:
            agg[p["date"]] = agg.get(p["date"], 0) + int(p["count"])
    return [{"date": d, "count": c} for d, c in sorted(agg.items())]


def trending_windows(
    session,
    *,
    country: str | None = None,
    kind: str | None = None,
    limit: int = 10,
    series_top: int = 0,
    target_lang: str | None = None,
    end: date | None = None,
    window_presets: tuple[tuple[str, int, int], ...] | None = None,
    live_budget_s: float | None = None,
) -> dict:
    """Rising keywords across THREE preset windows side by side (24h · 7d · 30d).

    The substrate for the Insights "Trends" redesign (maintainer-ruled 2026-06-16):
    each window reuses :func:`trending` (the SAME transparent recent-vs-prior rate
    ratio, never a composite score). Short windows are sparse on a young corpus, so
    each term carries its raw ``recent`` count (n) and the caller states the
    early-corpus honesty. No score; the ratio is a disclosed method.

    ADDITIVE (2026-08-01): ``end`` (EXCLUSIVE upper bound) is passed through to each
    preset's :func:`trending` call, anchoring all three to a CLOSED period instead of
    to today so the set is reproducible. ``window_presets`` overrides the preset table for a
    caller that needs a different cadence (a periodic document's daily / weekly /
    monthly / longer editions) -- same ``(label, window_days, baseline_days)`` shape.
    Both default to the shipped behaviour exactly.

    ADDITIVE: with ``series_top > 0``, the first ``series_top`` terms of each window
    gain a ``series`` list of ``{"date", "count"}`` daily points spanning that
    window's range (24h→1 day, 7d→7 days, 30d→30 days), so the frontend can draw an
    ooChart per term. The series REUSES :func:`trend` (bucket="day") — the numbers
    match the existing trend chart, counts only. ``series_top == 0`` (the default)
    returns the unchanged response (no ``series`` keys).

    ``live_budget_s`` (additive, 2026-10-16) bounds what the LIVE scan may spend on the whole call: with no rollup
    serving, the three windows are three whole-corpus reads that took 17 to 177 s each on a 12 M-mention corpus, so
    the Home poll ran into the 60 s statement deadline 2 times in 3. With a budget the windows are read from the
    shortest, which is the cheapest: a budget smaller than the longer windows' cost still keeps what it paid for
    (Home shows the week when it is there and else the first window that finished) instead of spending itself on a
    window it cannot finish. A window the budget does not reach, or that it stops part-way, is LEFT OUT of
    ``windows`` (an uncomputed window is not an empty one: the panels would say "no rising keywords") and named in
    ``skipped_windows``, and the payload says ``partial: true`` with a caveat; with NO window finished ``windows`` is
    empty and the panels must say "not computed" with that caveat, never their empty state.
    ``None`` (the default, every caller but the endpoint) is the unbounded read of before.
    """
    from src.database.query import ReadBudgetExceeded

    presets = list(window_presets or _TREND_WINDOWS)
    deadline = (time.monotonic() + float(live_budget_s)) if live_budget_s and live_budget_s > 0 else None
    order = list(range(len(presets)))  # the presets' own order: shortest (cheapest) window first
    built: dict[int, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    served_basis = None  # the rollup disclosure (D3): stale/rebuilding/as_of, surfaced once
    for idx in order:
        label, wdays, bdays = presets[idx]
        if deadline is not None and time.monotonic() >= deadline:
            skipped.append({"label": label, "window_days": wdays, "baseline_days": bdays, "reason": "time-budget",
                            "started": False})
            continue
        try:
            res = trending(
                session,
                window_days=wdays,
                baseline_days=bdays,
                country=country,
                kind=kind,
                limit=limit,
                # 24h on a young corpus is thin — don't gate it out; show n + caveat.
                min_recent=1 if wdays == 1 else 2,
                target_lang=target_lang,
                end=end,
                **({"read_deadline": deadline} if deadline is not None else {}),
            )
        except ReadBudgetExceeded:
            skipped.append({"label": label, "window_days": wdays, "baseline_days": bdays, "reason": "time-budget",
                            "started": True})
            continue
        if served_basis is None and res.get("basis"):
            served_basis = res["basis"]
        terms = res["terms"]
        if series_top > 0:
            # ONE `today` for every series in this window AND for the axis they are
            # drawn on — see _window_daily_series' note on the midnight straddle.
            series_today = date.today()
            for t in terms[:series_top]:
                if t.get("ring_id"):
                    # A ring's series = the sum of its members' daily series (the
                    # merged "ring:<id>" normalized doesn't resolve to a keyword).
                    t["series"] = _merge_daily_series(
                        _window_daily_series(session, m["normalized"], days=wdays,
                                             country=country, today=series_today)
                        for m in t.get("members", [])
                    )
                else:
                    t["series"] = _window_daily_series(
                        session, t["normalized"], days=wdays, country=country,
                        today=series_today,
                    )
        window_row: dict[str, Any] = {
            "label": label,
            "window_days": wdays,
            "baseline_days": bdays,
            "terms": terms,
            "count": res["count"],
            "scanned": res["scanned"],
        }
        if series_top > 0:
            # PRH-31: the AXIS the series above was drawn on. The points omit their
            # zero days (honest about the data), which a renderer placing points by
            # INDEX turns into a lie about time — day 1 and day 5 rendered adjacent.
            # The window has to come from here rather than be recomputed in the
            # browser: it must match the same `date.today()` `_window_daily_series`
            # sliced with, and it must survive the case where the newest observation
            # is older than the window, which is exactly when an axis fitted to the
            # data hides the quiet tail.
            from src.analytics.supergroup_stats import series_window

            window_row["series_window"] = series_window(wdays, today=series_today)
        built[idx] = window_row
    windows = [built[i] for i in sorted(built)]  # the presets' own order, whatever order they were read in
    out: dict[str, Any] = {
        "windows": windows,
        "method": (
            "Rising keywords per window: recent volume vs the prior-period rate "
            "(a disclosed ratio, never a score)."
        ),
        "caveat": (
            "Short windows (24h) are sparse on a young corpus — read the count (n) "
            "before the ratio; with many terms scanned, some ratios run high by chance."
        ),
    }
    if served_basis is not None:  # disclose that the windows were served from the (maybe stale) rollup
        out["basis"] = served_basis
    if skipped:
        skipped.sort(key=lambda w: next(i for i, p in enumerate(presets) if p[0] == w["label"]))
        out["partial"] = True
        out["skipped_windows"] = skipped
        out["live_budget_s"] = float(live_budget_s or 0)
        # English only, and it replaces the translated caveat: the panels print `caveat` and look a translation
        # up by its exact text, so a sentence with a variable would never find one (needs a locale key: open item).
        out["caveat"] = (
            "Partial: the keyword rollup is not serving this request, so the live scan was given a time budget and "
            "only the windows that finished within it are shown. The missing ones were skipped, not empty."
        )
    return out


def _group_pairs(
    pairs: list[dict],
    overrides: dict[str, dict] | None = None,
    lang_of=None,
) -> list[dict]:
    """Merge co-occurring surface variants into one family node (for the mind-map).

    Summed co-occurrence, the strongest member PMI, and the member forms listed —
    so ``Trump`` / ``Trump's`` / ``Donald Trump`` are one neighbour, not three.
    User overrides (manual merge/split) are honoured. When ``lang_of`` is given,
    cross-language rings are layered on top (``élection`` joins ``election``),
    with per-language counts kept visible.
    """
    from src.analytics.families import build_families

    by_norm = {p["normalized"]: p for p in pairs}
    out = []
    for fam in build_families(
        [
            {
                "normalized": p["normalized"],
                "term": p["term"],
                "kind": p["kind"],
                "mentions": p["cooccur"],
            }
            for p in pairs
        ],
        overrides or {},
    ):
        members = [by_norm[m["normalized"]] for m in fam.members if m["normalized"] in by_norm]
        out.append(
            {
                "term": fam.canonical,
                "normalized": fam.normalized,
                "kind": fam.kind,
                "cooccur": sum(p["cooccur"] for p in members),
                "n_b": max((p["n_b"] for p in members), default=0),
                "pmi": max((p["pmi"] for p in members), default=0.0),
                "variants": fam.variant_count,
                "members": [p["term"] for p in members],
            }
        )
    if lang_of is not None:
        out = _ring_merge_pairs(out, lang_of, overrides)
    out.sort(key=lambda p: (-p["pmi"], -p["cooccur"]))
    return out


def _ring_merge_pairs(rows: list[dict], lang_of, overrides) -> list[dict]:
    """Collapse association family-rows that belong to one cross-language ring."""
    from src.analytics import equivalence

    merged: list[dict] = []
    for gk, payload in equivalence.group_rows(rows, lang_of=lang_of, overrides=overrides):
        if gk == "solo":
            merged.append(payload)
            continue
        ring_id, members = payload
        meta = equivalence.ring_meta(ring_id)
        lead = max(members, key=lambda r: r["cooccur"])
        merged.append(
            {
                "term": meta.label if meta else ring_id,
                "normalized": f"ring:{ring_id}",
                "kind": lead["kind"],
                "cooccur": sum(r["cooccur"] for r in members),
                "n_b": max(r["n_b"] for r in members),
                "pmi": max(r["pmi"] for r in members),
                "variants": sum(r.get("variants", 1) for r in members),
                "members": [m for r in members for m in r["members"]],
                "ring_id": ring_id,
                "language_breakdown": {
                    (lang_of(r["normalized"]) or "?"): r["cooccur"] for r in members
                },
            }
        )
    return merged


def _window_filter(q, start=None, end=None):
    """Apply an observed_on window (ISO dates / date objects) to a mention query."""
    if start:
        q = q.filter(KeywordMentionRead.observed_on >= start)
    if end:
        q = q.filter(KeywordMentionRead.observed_on <= end)
    return q


def _resolved_label(kw: Any, *, full: bool = False) -> dict | None:
    """The ``resolved`` block a display surface renders, or an honest ``None``.

    A concept can be searched through a ring whose typed form this corpus does not carry
    — a French reader types ``climat`` into a corpus holding only ``climate`` — and the
    ring path deliberately survives that. What it must NOT do is render a label for a
    keyword that does not exist: ``resolved`` is the sentence "this is the keyword you
    are looking at", so an absent one is ``None`` and the ``concept`` block beside it is
    what names the ring. mypy caught the first version of this reading ``kw.term`` off a
    ``Keyword | None``; it was a real defect, not a typing nit.
    """
    if kw is None:
        return None
    out = {"term": kw.term, "kind": kind_of(kw)}
    if full:
        out["normalized"] = kw.normalized_term
    return out


def _concept_seed_ids(concept: Any, kw: Any) -> list[int]:
    """The keyword ids ONE aggregate should filter on — the ring's, or just the term's.

    Q417 computes an aggregate PER RING "when the term is in one". ``concept`` is the
    :class:`ConceptKeywords` the caller resolved once; when it names a ring the corpus
    carries, every form is in scope, and otherwise this is the single id the pre-ring
    code used, so the aggregate is byte-identical.
    """
    if concept is not None and concept.is_ring:
        return concept.ids
    return [int(kw.id)]


def associations(
    session,
    term: str,
    *,
    limit: int = 20,
    min_cooccur: int = 2,
    group: bool = False,
    days: int | None = None,
    start=None,
    end=None,
    corpus_total: int | None = None,
    article_cap: int | None = None,
    concept: Any = None,
    hidden_predicate: Any = None,
) -> dict:
    """Keywords that co-occur with ``term`` in the same articles, ranked by PMI.

    With ``group=True`` the neighbours are merged into entity families (one node
    per entity instead of one per surface form) — see src/analytics/families.py.
    ``days`` / ``start`` / ``end`` window the analysis (maintainer 2026-06-11:
    the date spectrum is tweakable); PMI is then computed WITHIN the window —
    the method string says so.

    ``corpus_total`` (the PMI denominator = distinct articles in the window) may be
    passed pre-computed so a caller running many associations() in a loop — the layered
    keyword graph — computes that scan ONCE instead of once per call; when ``None`` it is
    computed here (byte-identical). ``article_cap`` bounds a very frequent term's article
    set to a DETERMINISTIC, time-spanning sample so the co-occurrence aggregation stays
    bounded regardless of corpus size; when it truncates, ``articles_bounded`` is set and
    ``articles_sampled`` reports the sample size (never a silent cut). Both default to the
    un-bounded behaviour, so the /associations endpoint and every existing caller are
    unchanged. ``hidden_predicate`` (row 578) is :func:`_hidden_predicate`'s answer, passed by a caller that runs
    many associations() in one request (the layered graph) so the keyword-filter settings and the stoplist are read
    once per request rather than once per call; ``None`` builds it here, as before.
    """
    if days and not start:
        start = date.today() - timedelta(days=days)
    # EXACT ONLY (audit §4.1, P0): this powers the mind-map's CENTRE-node label and
    # its co-occurring-keyword labels -- the same homograph vector as trend().
    kw = resolve_keyword(session, term, exact=True)
    if kw is None and not (concept is not None and concept.is_ring):
        return {"term": term, "resolved": None, "pairs": []}
    # Q512: the ring is the mind-map's CENTRE node, so the seed is the whole concept and
    # the co-occurrence exclusion has to drop EVERY form of it -- otherwise `climat`
    # comes back as the strongest "association" of `climate`, which is the concept
    # talking to itself.
    seed_ids = _concept_seed_ids(concept, kw) if kw is not None else (concept.ids if concept else [])
    if not seed_ids:
        return {"term": term, "resolved": None, "pairs": []}
    # Row 543: the same count, reused while nothing it reads can have changed (src/analytics/pmi_total.py).
    total = corpus_total if corpus_total is not None else pmi_total.corpus_article_total(session, start, end)
    target_articles = [
        a
        for (a,) in _window_filter(
            session.query(KeywordMentionRead.article_id).filter(
                KeywordMentionRead.keyword_id.in_(seed_ids),
                # The article set is the population the PMI is computed over, and the one the
                # min_cooccur floor and n_a are read from (the corpus total above and in the
                # layered graph leave a stand-in out the same way): a mention kept for a lost
                # article is none of them. What this does NOT reach is n_b (below): it has to stay
                # equal to the maintained ``Keyword.article_count`` counter, which the corpus-wide
                # branch reads with no query and which counts a mention kept for a lost article,
                # and gating the windowed branch's grouped count alone would put the two branches
                # of this function on different bases. A co-keyword mentioned at k lost articles is
                # therefore counted k times more than its real articles: the pair's PMI reads lower
                # by log2((n_b + k) / n_b), n_b being the count over real articles (always
                # downward), and no floor reads n_b (its callers only display it).
                not_a_stand_in_article_id(KeywordMentionRead.article_id),
                not_counted(KeywordMentionRead.article_id),  # R831
            ),
            start,
            end,
        ).distinct()
    ]
    articles_total = len(target_articles)
    articles_bounded = False
    # Audit finding 2026-07-17: with no explicit article_cap (the direct GET
    # /api/insights/associations endpoint -- "powers the mind-map" -- and the top_terms/
    # trending cooccur enrichment both call associations() this way), a term co-occurring
    # in more than SQLite's historical ~999 bound-variable ceiling worth of articles made
    # the .in_(target_articles) query below raise "OperationalError: too many SQL
    # variables" -- a real 500 on a popular term in any moderately large corpus. The
    # EFFECTIVE cap is always at least the SQLite-safe bound (GRAPH_ARTICLE_CAP=900,
    # the same repo-wide invariant as layered_graph/latest.py/_IN_CHUNK modules), even
    # when the caller passed none; an explicit article_cap above that is honestly
    # clamped down to it too (a crash-guaranteeing operator setting would be worse than a
    # disclosed, safe sample). This can only ever CHANGE behaviour that previously
    # crashed (any term whose article set already exceeded 900 was already broken).
    effective_cap = min(article_cap, GRAPH_ARTICLE_CAP) if article_cap is not None else GRAPH_ARTICLE_CAP
    if articles_total > effective_cap:
        # Bound a very frequent term to a DETERMINISTIC sample of EXACTLY ``effective_cap``
        # ids spread EVENLY across the full sorted range (index projection i*N//cap) —
        # no recency bias (cross-time recall is sacred), reproducible, and it caps both the
        # co-occurrence scan below and the IN() size. (A plain ``[::step]`` would waste half
        # the budget just past the boundary, e.g. 1201 ids -> 601.)
        ordered = sorted(target_articles)
        target_articles = [
            ordered[(i * articles_total) // effective_cap] for i in range(effective_cap)
        ]
        articles_bounded = True
    n_a = len(target_articles)
    if not target_articles or total == 0:
        return {
            "term": term,
            "resolved": _resolved_label(kw),
            "corpus_articles": int(total),
            "n_articles_with_term": n_a,
            "pairs": [],
        }

    # Row 578: ``count(*)``, not ``count(DISTINCT article_id)``. Grouped by keyword_id, the two are equal because the
    # mention table declares one row per (keyword, article): ``ix_mention_keyword_article`` is UNIQUE (models.py,
    # the mention table args), and the bulk window never drops it (bulk_build: "THE UNIQUE INDEXES ARE NEVER
    # DROPPED"). The DISTINCT built a second B-tree per keyword: 28% of this statement on a 20k store.
    co_rows = (
        _window_filter(
            session.query(KeywordMentionRead.keyword_id, func.count()),
            start,
            end,
        )
        .filter(
            KeywordMentionRead.article_id.in_(target_articles),
            KeywordMentionRead.keyword_id.notin_(seed_ids),
        )
        .group_by(KeywordMentionRead.keyword_id)
        .having(func.count() >= min_cooccur)
        .all()
    )
    is_hidden = hidden_predicate if hidden_predicate is not None else _hidden_predicate()
    # De-N+1 (Slice-4 PR-3, via the Slice-2 counters): the old loop ran TWO queries per
    # co-occurring keyword — a COUNT(DISTINCT article_id) for n_b AND a session.get(Keyword)
    # — which dominated this endpoint on a large corpus (field report: 76 s). Both are now
    # batched:
    #   * the co-keyword Keyword rows in ONE query (not N gets);
    #   * n_b (distinct articles mentioning each co-keyword) corpus-wide == the maintained
    #     ``article_count`` counter (BYTE-IDENTICAL: it IS COUNT(DISTINCT article_id), kept
    #     exact by store.py + reconciled), so ZERO query; when a window is set the counters
    #     don't apply, so n_b comes from ONE grouped query over the co-keyword ids.
    # Audit finding 2026-07-17: `kids` is the set of DISTINCT co-occurring keyword
    # ids across `target_articles` (already bounded to GRAPH_ARTICLE_CAP articles),
    # but the number of DISTINCT KEYWORDS mentioned across those articles has no
    # independent bound of its own -- easily >900 in a large, multilingual,
    # many-source corpus even at min_cooccur's default of 2. Chunked below (the
    # same `.in_()` overflow class the neighbouring article_cap fix was written
    # for, on the query one step downstream of it).
    kids = [kid for kid, _ in co_rows]
    k2_by_id: dict[int, Any] = {}
    # Row 578: only the columns the loop below reads, as rows, not a whole Keyword entity per co-occurring keyword
    # (12% of a term mind map at 300k articles). ``kind_of`` reads is_entity and entity_type by name, as on the entity.
    for chunk in _chunked(kids):
        k2_by_id.update({
            k.id: k
            for k in session.query(
                Keyword.id, Keyword.term, Keyword.normalized_term, Keyword.language, Keyword.article_count,
                Keyword.is_entity, Keyword.entity_type,
            ).filter(Keyword.id.in_(chunk))
        })
    nb_by_id: dict[int, int] = {}
    if kids and (start or end):
        for chunk in _chunked(kids):
            nb_by_id.update(
                {
                    int(kid): int(c)
                    for kid, c in _window_filter(
                        session.query(KeywordMentionRead.keyword_id, func.count()),  # row 578: unique per (keyword, article)
                        start,
                        end,
                    )
                    .filter(KeywordMentionRead.keyword_id.in_(chunk), not_counted(KeywordMentionRead.article_id))  # R831
                    .group_by(KeywordMentionRead.keyword_id)
                    .all()
                }
            )
    # R831: the corpus-wide counter still holds the articles queued for screening (the screening keeps it as it always has),
    # so their share is taken off at query time, as every reader of the counters does (quarantine_scope).
    queued_share = pending_keyword_contributions(session, kids) if kids and not (start or end) else {}
    pairs = []
    stored_lang: dict[str, str | None] = {}
    for kid, co in co_rows:
        co = int(co)
        k2 = k2_by_id.get(kid)
        if k2 is None or is_hidden(k2.normalized_term):
            continue
        if start or end:
            n_b = nb_by_id.get(int(kid), 0) or 1
        else:
            # corpus-wide: the maintained counter == COUNT(DISTINCT article_id) for kid.
            n_b = max(0, int(k2.article_count or 0) - queued_share.get(int(kid), (0, 0))[1]) or 1
        pmi = math.log2((co * total) / (n_a * n_b)) if co > 0 else 0.0
        stored_lang[k2.normalized_term] = k2.language
        pairs.append(
            {
                "term": k2.term,
                "normalized": k2.normalized_term,
                "kind": kind_of(k2),
                "cooccur": co,
                "n_b": int(n_b),
                "pmi": round(pmi, 3),
            }
        )
    pairs.sort(key=lambda p: (-p["pmi"], -p["cooccur"]))
    ringed = False
    if group:
        pairs = _group_pairs(
            pairs, load_overrides(session), lang_of=_ring_lang_of(session, stored_lang)
        )
        ringed = any(p.get("ring_id") for p in pairs)
    caveat = "Association is not causation; PMI on small samples is noisy."
    if ringed:
        caveat += " " + _RING_CAVEAT
    result = {
        "term": term,
        "resolved": _resolved_label(kw, full=True),
        "corpus_articles": int(total),
        # The TRUE population (articles mentioning the term), even when the co-occurrence
        # below was computed over a bounded SAMPLE of them — the honest count, never the
        # sample size (which, when bounded, is reported separately as ``articles_sampled``).
        "n_articles_with_term": articles_total,
        "grouped": group,
        "pairs": pairs[:limit],
        "window": {"days": days, "start": str(start) if start else None, "end": str(end) if end else None},
        "method": "pointwise mutual information over article co-occurrence"
        + (" within the selected window" if (start or end) else ""),
        "caveat": caveat,
    }
    if article_cap is not None or articles_bounded:
        # Present when the caller asked for bounding (the graph) OR the internal
        # SQLite-safety net actually fired (audit finding 2026-07-17: this must never be
        # silent -- a truncated result with no disclosure is exactly the "no silent
        # truncation" honesty rule this codebase enforces elsewhere). Byte-unchanged for
        # every caller whose term's article set was already under the safety bound (the
        # overwhelming common case), which is what "byte-unchanged" ever meant in practice.
        result["articles_sampled"] = n_a
        result["articles_bounded"] = articles_bounded
        if articles_bounded:
            result["caveat"] = (
                f"{caveat} Computed over a {n_a}-of-{articles_total} time-spanning sample "
                "of this term's articles (bounded for responsiveness)."
            )
    return result


# The bucket for a source whose channel was never asserted (NULL/blank source_type).
# NOT coalesced to "news" (the ORM default) — a NULL was never ASSERTED as news, and
# labelling it so would fabricate the very "asserted fact" the class promises AND make
# the facet count disagree with the /api/articles?source_type= filter (which matches on
# the real value, so it excludes NULL rows). Both the facet and the filter treat this
# reserved key as "channel not asserted".
SOURCE_TYPE_UNTYPED = "untyped"


def source_type_facets(session) -> dict:
    """Article counts per raw source CHANNEL (Source.source_type) — the content-
    provenance S2 facet, so the corpus can be sliced by channel (news/newsletter/wiki/
    statistics/law/market/discovery/...).

    An ASSERTED descriptive fact known by construction (the ingest path / catalog sets
    the channel), NEVER a quality/credibility score. Counts only. A source whose channel
    was never asserted (NULL/blank source_type — e.g. a restore-merged or wikidata-
    untyped source) is bucketed HONESTLY under ``SOURCE_TYPE_UNTYPED``, never relabelled
    as the default 'news'. PERF: counted per source from the covering index ``idx_article_feed_scan``
    alone (``source_article_counts``), never an article row, then folded onto the small
    sources table; Article.source_id is NOT NULL, so every article is counted exactly once.
    """
    # QUARANTINED articles are excluded here for the same reason the docstring
    # below gives: ``_query_articles`` applies this condition ALWAYS, not as an
    # optional filter (src/api/main.py:1150, and again at :1269 for the
    # explicit-id path), so without it the facet promised more articles than
    # clicking it delivers -- and the equality was not a nicety, it was stated
    # as a property. Found by an adversarial review of a proposed waffle chart:
    # a discrepancy that is quiet in a chip label becomes COUNTABLE the moment
    # one square means one article.
    #
    # Counted per source from ``idx_article_feed_scan`` alone, then folded onto the
    # small sources table here (field test 2026-11-14 row 59: the join read every
    # article ROW, text included, and timed out at 60 s after an unlock; see
    # ``src.analytics.source_article_counts``). An article whose source row is missing
    # is left out, as the inner join left it out.
    per_source = unquarantined_counts_by_source(session)
    type_of = dict(session.query(Source.id, Source.source_type).all())
    counts: dict[str, int] = {}
    for sid, c in per_source.items():
        if sid not in type_of:
            continue
        st = type_of[sid]
        # Normalise identically to the filter (lowercase; NULL/blank -> untyped), so the
        # facet count for a channel EQUALS what clicking it in /api/articles returns.
        key = (st or "").strip().lower() or SOURCE_TYPE_UNTYPED
        counts[key] = counts.get(key, 0) + int(c)
    facets = [
        {"source_type": st, "articles": n}
        for st, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "facets": facets,
        "total": sum(f["articles"] for f in facets),
        "method": (
            "Article counts grouped by the source's asserted source_type channel "
            f"(lowercased; a source with no asserted channel is bucketed '{SOURCE_TYPE_UNTYPED}')."
        ),
        "caveat": (
            "An asserted descriptive channel known by construction (the ingest path / "
            "catalog), never a quality or credibility score. Counts only."
        ),
    }


def keyword_stats(
    session,
    term: str,
    *,
    window_days: int = 7,
    baseline_days: int = 30,
    cooccur_limit: int = 5,
    concept: Any = None,
) -> dict:
    """Compact hover stats for ONE keyword (the clickable-in-article-keyword hover):
    total mentions + distinct-article spread + a windowed recent-vs-prior RATE + the
    top co-occurring keywords. Counts only, method + caveat, NO score.

    PERF (codec-decrypt lesson): mention n and article spread come from a single
    aggregate over the keyword_mentions rows for THIS keyword_id (index-only via
    ix_mention_covering) — NEVER the keyword_mentions -> articles join that drags
    article pages through the SQLCipher codec. The trend windows scan the same
    keyword_id-scoped rows on observed_on; co-occurrences reuse :func:`associations`
    (which itself avoids the article join).
    """
    empty_trend = {
        "window_days": window_days, "baseline_days": baseline_days,
        "recent": 0, "prior": 0, "recent_per_day": 0.0, "prior_per_day": 0.0,
        "expected": 0.0, "growth": 0.0, "growth_is_ratio": False,
    }
    # EXACT ONLY (audit §4.1, P0): the hover-stats bubble renders ``resolved.term`` as
    # the keyword being described. Every caller passes an already-stored keyword's own
    # ``.term`` text (a hovered chip), so this can only ever refuse a genuine collision,
    # never a legitimate lookup.
    kw = resolve_keyword(session, term, exact=True)
    if kw is None:
        return {
            "term": term, "resolved": None, "mentions": 0, "articles": 0,
            "trend": empty_trend, "cooccurrences": [],
            "method": "no stored keyword matched this term",
            "caveat": "This term is not in your corpus yet — no counts to show.",
        }

    # Exact mention n + distinct-article spread over this keyword's mention rows.
    # ix_mention_keyword_article is UNIQUE on (keyword_id, article_id), so a distinct
    # article count is the row count; both served index-only (no article decrypt).
    stat_ids = _concept_seed_ids(concept, kw)
    row = (
        session.query(
            func.count(func.distinct(KeywordMentionRead.article_id)),
            func.coalesce(func.sum(KeywordMentionRead.count), 0),
        )
        .filter(KeywordMentionRead.keyword_id.in_(stat_ids), not_counted(KeywordMentionRead.article_id))
        .one()
    )
    distinct_articles, total_mentions = int(row[0] or 0), int(row[1] or 0)

    # Windowed recent-vs-prior RATE for this keyword — the SAME transparent ratio
    # trending() uses (recent volume vs the prior-period rate), scanning only this
    # keyword's mention rows (keyword_id + observed_on range on ix_mention_keyword_date).
    # This is a BOUNDED mention-table read for one keyword (small rows, never article
    # content), NOT index-only (count isn't in that index) and NEVER the articles join.
    today = date.today()
    w_start = today - timedelta(days=window_days)
    b_start = w_start - timedelta(days=baseline_days)

    def _sum(lo, hi) -> int:
        return int(
            session.query(func.coalesce(func.sum(KeywordMentionRead.count), 0))
            .filter(
                KeywordMentionRead.keyword_id.in_(stat_ids),
                KeywordMentionRead.observed_on >= lo,
                KeywordMentionRead.observed_on < hi,
                not_counted(KeywordMentionRead.article_id),
            )
            .scalar()
            or 0
        )

    recent = _sum(w_start, today + timedelta(days=1))
    prior = _sum(b_start, w_start)
    expected = (prior / baseline_days) * window_days
    # Same defined ratio as trending(), and the same sentinel when there is no
    # baseline to divide by — so it carries the same flag rather than leaving a
    # second consumer to re-derive it (or to print a count as a multiple).
    #
    # The flag was computed here and then NOT published (fixed 2026-08-13): the
    # comment above claimed the payload carried it while `trend_block` omitted it,
    # so the hover's one consumer had nothing to read and printed the sentinel as
    # `Nx`. `_is_ratio` matches ruff's dummy-variable pattern, so an unused-local
    # rule could never have caught it either.
    _g, is_ratio = _growth_of(recent, expected)
    growth = round(_g, 2)
    trend_block = {
        "window_days": window_days,
        "baseline_days": baseline_days,
        "recent": recent,
        "prior": prior,
        "recent_per_day": round(recent / window_days, 3),
        "prior_per_day": round(prior / baseline_days, 3),
        "expected": round(expected, 2),
        "growth": growth,
        "growth_is_ratio": is_ratio,
    }

    # Top co-occurring keywords (count + PMI), reusing the vetted co-occurrence path.
    cooccur: list[dict] = []
    if cooccur_limit > 0:
        assoc = associations(session, kw.term, limit=cooccur_limit, min_cooccur=2, group=False)
        cooccur = [
            {"term": p["term"], "normalized": p.get("normalized"),
             "cooccur": p["cooccur"], "pmi": p["pmi"]}
            for p in assoc.get("pairs", [])
        ]

    return {
        "term": term,
        "resolved": {
            "term": kw.term, "normalized": kw.normalized_term,
            "kind": kind_of(kw), "language": kw.language,
        },
        "mentions": total_mentions,
        "articles": distinct_articles,
        "trend": trend_block,
        "cooccurrences": cooccur,
        "method": (
            "Mention n and article spread are exact counts over this keyword's "
            "mention index (no article decrypt). The trend is recent volume vs the "
            "prior-period rate (a transparent ratio, not a significance test). "
            "Co-occurrences are keywords sharing an article, by count and PMI."
        ),
        "caveat": (
            "Counts only, never a score. The trend ratio is noisy on a young corpus; "
            "co-occurrence and PMI are association, not causation. Deduced from your "
            "corpus, not a claim about the world."
        ),
    }


def context(
    session, term: str, *, limit: int = 10, window: int = 180, concept: Any = None
) -> dict:
    """Recent mention snippets for a keyword — or for its whole RING (Q417).

    ``concept`` is the :class:`ConceptKeywords` the caller resolved ONCE for this tab
    (Q501/Q417). When it names a ring the corpus carries, the aggregate is computed over
    every form of the concept; otherwise this is byte-identical to the single-keyword
    behaviour that preceded it.
    """
    # EXACT ONLY (audit §4.1, P0): the snippet list is headed by ``resolved.term`` and
    # rendered as "this keyword's mentions" -- the same display-label surface as
    # trend()/associations(), reached through the same exploreTerm() search box, so a
    # fuzzy answer here would silently re-open the bug those two just closed.
    kw = resolve_keyword(session, term, exact=True)
    if kw is None:
        return {"term": term, "resolved": None, "mentions": []}
    rows = (
        session.query(KeywordMentionRead, Article)
        .join(Article, Article.id == KeywordMentionRead.article_id)
        .filter(KeywordMentionRead.keyword_id.in_(_concept_seed_ids(concept, kw)), not_a_stand_in_article_id(KeywordMentionRead.article_id))
        .order_by(KeywordMentionRead.observed_on.desc(), KeywordMentionRead.id.desc())
        .limit(limit)
        .all()
    )
    items = []
    for m, a in rows:
        content = a.get_content() or ""
        off = m.first_offset or 0
        start, end = max(0, off - window), min(len(content), off + window)
        snippet = content[start:end].strip()
        items.append(
            {
                "article_id": a.id,
                "title": a.title,
                "url": a.url,
                "source": a.source.name if a.source else None,
                "observed_on": m.observed_on.isoformat() if m.observed_on else None,
                "country": m.country,
                "city": m.city,
                "snippet": ("…" if start > 0 else "")
                + snippet
                + ("…" if end < len(content) else ""),
            }
        )
    return {
        "term": term,
        "resolved": {"term": kw.term, "kind": kind_of(kw)},
        "count": len(items),
        "mentions": items,
    }


def map_needs_the_live_read(tallies: Tallies) -> bool:
    """Whether the file holds one country under two spellings (``fr`` and ``FRA``: a state no migration leaves, only a hand can make it). Counted apart,
    their top lists cannot be joined into one afterwards."""
    code = CountryCode().process_result_value
    cities = {(city, code(country, None)) for city, country in tallies.cities}
    return len({code(c, None) for c in tallies.countries}) < len(tallies.countries) or len(cities) < len(tallies.cities)


def _map_from_tallies(
    session, tallies: Tallies, days: int | None, kind: str | None, top_per_area: int, min_mentions: int, kind_cols: Any
) -> dict:
    """``map_data``'s answer from counts already made: only the words that won a place are looked up."""
    if days is None or kind is not None or min_mentions != 1:
        raise ValueError("these counts are of every kind of word, with no floor, over a number of days")
    tallies.must_cover(date.today(), map_days=days, map_top=top_per_area)
    ids = sorted({kid for tops in (tallies.countries, tallies.cities) for top in tops.values() for kid, _n in top})
    words: dict[int, tuple[str, str]] = {}
    for i in range(0, len(ids), 500):
        for kid, term, is_ent, ent_type in session.query(
            Keyword.id, Keyword.term, Keyword.is_entity, Keyword.entity_type
        ).filter(Keyword.id.in_(ids[i : i + 500])):
            words[int(kid)] = (term, kind_cols(is_ent, ent_type))

    def _top(counted: list[tuple[int, int]]) -> list[dict]:
        return [{"term": words[kid][0], "kind": words[kid][1], "mentions": n} for kid, n in counted if kid in words]

    # The counts speak the file's own country codes, which this read did not convert; every page speaks the app's.
    code = CountryCode().process_result_value
    # The live read lists the cities by their heaviest word before it sorts them by name, which decides between two of one name.
    by_weight = sorted(tallies.cities.items(), key=lambda kv: (-kv[1][0][1], kv[1][0][0], kv[0][1] or ""))
    return {
        "days": days,
        "kind": kind,
        "countries": [{"code": c, "top": _top(t)}
                      for c, t in sorted(((code(c, None), t) for c, t in tallies.countries.items()), key=lambda ct: ct[0])],
        "cities": sorted(
            ({"name": city, "country": code(country, None), "top": _top(t)} for (city, country), t in by_weight),
            key=lambda c: c["name"] or "",
        ),
    }


def map_data(
    session,
    *,
    days: int | None = 30,
    kind: str | None = None,
    top_per_area: int = 5,
    min_mentions: int = 1,
    budget_s: float | None = None,
    tallies: Tallies | None = None,
) -> dict:
    """Top keywords per country and per city (from denormalised mention facets).

    ``tallies``: the window as ``src.analytics.window_pass`` counted it for several pages at once (row 1535); without it this
    function counts for itself. Same answer either way.

    ``budget_s`` (additive, 2026-10-16): two whole-slice aggregations, countries then cities, each a scan of the
    window's mentions with no index on either area column. When the countries aggregation alone has spent the
    budget, the cities one is NOT started: the payload says ``partial: true`` and ``skipped: ["cities"]`` with an
    empty ``cities`` (an uncomputed list is not an empty one, and the caller must not read it as "no cities"). It
    bounds when the SECOND scan may start; the first runs under the caller's hard statement deadline."""
    is_hidden = _hidden_predicate()
    started = time.monotonic()

    def _kind_cols(is_entity, entity_type) -> str:
        # kind_of() over plain columns: the map aggregates thousands of
        # (area, keyword) groups, and materialising full ORM entities for each
        # measurably dominates the endpoint at corpus scale (perf batch).
        if not is_entity:
            return "term"
        return entity_type or "entity"

    def _agg(area_col):
        q = (
            session.query(
                area_col,
                Keyword.term,
                Keyword.normalized_term,
                Keyword.is_entity,
                Keyword.entity_type,
                func.sum(KeywordMentionRead.count).label("m"),
            )
            .join(Keyword, Keyword.id == KeywordMentionRead.keyword_id)
            .filter(area_col.isnot(None), not_counted(KeywordMentionRead.article_id))  # R831
        )
        if days:
            q = q.filter(KeywordMentionRead.observed_on >= date.today() - timedelta(days=days))
        q = _apply_kind(q, kind)
        rows = (
            q.group_by(area_col, Keyword.id).order_by(func.sum(KeywordMentionRead.count).desc(), Keyword.id).all()
        )
        areas: dict[str, list] = {}
        for area, term, norm, is_ent, ent_type, m in rows:
            if is_hidden(norm):
                continue
            lst = areas.setdefault(area, [])
            if len(lst) < top_per_area and int(m) >= min_mentions:
                lst.append(
                    {"term": term, "kind": _kind_cols(is_ent, ent_type), "mentions": int(m)}
                )
        return areas

    def _agg_cities():
        q = (
            session.query(
                KeywordMentionRead.city,
                KeywordMentionRead.country,
                Keyword.term,
                Keyword.normalized_term,
                Keyword.is_entity,
                Keyword.entity_type,
                func.sum(KeywordMentionRead.count).label("m"),
            )
            .join(Keyword, Keyword.id == KeywordMentionRead.keyword_id)
            .filter(KeywordMentionRead.city.isnot(None), not_counted(KeywordMentionRead.article_id))  # R831
        )
        if days:
            q = q.filter(KeywordMentionRead.observed_on >= date.today() - timedelta(days=days))
        q = _apply_kind(q, kind)
        rows = (
            q.group_by(KeywordMentionRead.city, KeywordMentionRead.country, Keyword.id)
            .order_by(func.sum(KeywordMentionRead.count).desc(), Keyword.id, KeywordMentionRead.country)
            .all()
        )
        out: dict[tuple, dict] = {}
        for city, country, term, norm, is_ent, ent_type, m in rows:
            if is_hidden(norm):
                continue
            slot = out.setdefault((city, country), {"name": city, "country": country, "top": []})
            if len(slot["top"]) < top_per_area and int(m) >= min_mentions:
                slot["top"].append(
                    {"term": term, "kind": _kind_cols(is_ent, ent_type), "mentions": int(m)}
                )
        return list(out.values())

    if tallies is not None:
        return _map_from_tallies(session, tallies, days, kind, top_per_area, min_mentions, _kind_cols)
    countries = _agg(KeywordMentionRead.country)
    out: dict[str, Any] = {
        "days": days,
        "kind": kind,
        "countries": [{"code": c, "top": t} for c, t in sorted(countries.items())],
    }
    spent = time.monotonic() - started
    if budget_s and budget_s > 0 and spent >= budget_s:
        out.update({
            "cities": [],
            "partial": True,
            "skipped": ["cities"],
            "live_budget_s": float(budget_s),
            "caveat": (
                f"The country list took {spent:.0f} s of the {budget_s:.0f} s this view may spend, so the city list was not "
                "computed and is left empty here: that is not the same as no city being mentioned. Open the map again "
                "when the machine is less busy (this view reads the live data, not the rollup)."
            ),
        })
        return out
    out["cities"] = sorted(_agg_cities(), key=lambda c: c["name"] or "")
    return out


def status_totals(session) -> dict:
    """The index-backed part of :func:`status`: article, keyword and entity totals. No scan of ``keyword_mentions``.

    R831(2): these are STATUS totals (what is stored and how far the index has got), not analyses, so they count every
    article and say what they hold: ``quarantined`` (index-only, idx_article_quarantined) and ``not_screened`` (the queue's
    own primary key). Either is absent, never 0, when it could not be read."""
    from src.analytics.quarantine_scope import not_counted_tally

    total_articles = session.query(func.count(Article.id)).scalar() or 0
    keywords = session.query(func.count(Keyword.id)).scalar() or 0
    entities = (
        session.query(func.count(Keyword.id)).filter(Keyword.is_entity.is_(True)).scalar() or 0
    )
    out: dict = {"total_articles": int(total_articles), "keywords": int(keywords), "entities": int(entities)}
    # An unreadable count is not a zero: say nothing.
    with contextlib.suppress(Exception):
        out["quarantined"] = int(session.query(func.count(Article.id)).filter(Article.quarantined.is_(True)).scalar() or 0)
    tally = not_counted_tally(session)
    for key in ("not_screened", "not_analysed"):  # R832: the second reason, disjoint from the first; absent when unread
        if key in tally:
            out[key] = int(tally[key])
    return out


def status_indexed_articles(session) -> int:
    """Distinct articles with at least one keyword mention: one full scan of the mention index."""
    return int(session.query(func.count(func.distinct(KeywordMentionRead.article_id))).scalar() or 0)


def status_mentions(session) -> int:
    """Every keyword mention: the second full scan of the mention index."""
    return int(session.query(func.count(KeywordMentionRead.id)).scalar() or 0)


def status(session) -> dict:
    """Indexing status for the Insights tab, complete and blocking.

    Every count here is the REAL, EXACT value (a counter-derived ``SUM(article_count)`` would be cheaper per compute but can
    drift silently on a cascade delete, and presenting a wrong number as exact would breach the honesty non-negotiable).

    The two mention scans (:func:`status_indexed_articles`, :func:`status_mentions`) are the only O(n) part, and a route that is
    polled must not call this on the request thread: ``/api/insights/status`` serves the totals at once and runs the two scans
    in the background, carried for ten times their measured duration (see :mod:`src.api.insights`). This function stays the plain,
    complete computation the tests and any caller that wants it blocking use."""
    out = status_totals(session)
    indexed = status_indexed_articles(session)
    out["indexed_articles"] = indexed
    out["remaining"] = out["total_articles"] - indexed
    out["mentions"] = status_mentions(session)
    return {
        "total_articles": out["total_articles"],
        "indexed_articles": out["indexed_articles"],
        "remaining": out["remaining"],
        "keywords": out["keywords"],
        "entities": out["entities"],
        "mentions": out["mentions"],
    }


def who_aggregate(
    session,
    *,
    entity_class: str | None = None,
    days: int | None = None,
    country: str | None = None,
    limit: int = 50,
    min_articles: int = 1,
) -> dict:
    """Corpus-wide WHO: people and organizations DEDUCED from article text
    (the When/Where/Who substrate, T12), aggregated by surface name + class.

    Honest counts only — there is NO score. Each row reports the number of
    DISTINCT articles the name appears in (``articles``) and the summed
    in-article occurrence count (``mentions``). Names are lexical surface
    forms: the extractor does not disambiguate identities (two different
    people sharing a name merge into one row; an organisation name that is
    also a common word is not separated), so every figure is DEDUCED from
    text, never a confirmed identity. Rows are ordered by article spread, then
    by mentions. ``coverage`` states the denominator honestly: how many
    articles carry any who-extraction at all.
    """
    cls = entity_class if entity_class in ("person", "organization") else None
    since = date.today() - timedelta(days=days) if days else None
    cc = country.lower() if country else None

    def _scoped(query):
        query = query.filter(not_counted(ArticleEntity.article_id))  # R831: the figures and the coverage denominator alike
        if cls:
            query = query.filter(ArticleEntity.entity_class == cls)
        if since is not None or cc is not None:
            query = query.join(Article, Article.id == ArticleEntity.article_id)
            if since is not None:
                query = query.filter(Article.published_at >= since)
            if cc is not None:
                query = query.filter(Article.country == cc)
        return query

    arts_expr = func.count(func.distinct(ArticleEntity.article_id))
    men_expr = func.sum(ArticleEntity.mentions)
    q = _scoped(
        session.query(
            ArticleEntity.name,
            ArticleEntity.entity_class,
            arts_expr.label("arts"),
            men_expr.label("m"),
        )
    ).group_by(ArticleEntity.name, ArticleEntity.entity_class)
    if min_articles > 1:
        q = q.having(arts_expr >= min_articles)
    # Row 398 (anti-capping): ``total`` counts every group the same filters and
    # threshold keep, so a list cut at ``limit`` can say so instead of guessing.
    total = int(session.query(func.count()).select_from(q.subquery()).scalar() or 0)
    rows = q.order_by(arts_expr.desc(), men_expr.desc()).limit(limit).all()

    coverage = (
        _scoped(session.query(func.count(func.distinct(ArticleEntity.article_id)))).scalar() or 0
    )

    entities = [
        {
            "name": name,
            "class": ecls,
            "articles": int(arts or 0),
            "mentions": int(m or 0),
        }
        for name, ecls, arts, m in rows
    ]
    return {
        "count": len(entities),
        "total": total,
        "truncated": total > len(entities),
        "entity_class": cls,
        "days": days,
        "country": cc,
        "min_articles": min_articles,
        "coverage_articles": int(coverage),
        "method": (
            "Lexical surface names deduced from article text at ingest "
            "(extractor lexical-v1), aggregated by exact name + class. Names "
            "are NOT disambiguated: same-name people merge and a name is not "
            "a confirmed identity. Figures are distinct-article spread and "
            "summed in-text mentions; there is no score."
        ),
        "caveat": "Deduced from text, never confirmed.",
        "entities": entities,
    }


def where_aggregate(
    session,
    *,
    kind: str | None = None,
    days: int | None = None,
    country: str | None = None,
    limit: int = 50,
    min_articles: int = 1,
    placed_only: bool = False,
) -> dict:
    """Corpus-wide WHERE: places DEDUCED from article text (the When/Where/Who
    substrate, T12), aggregated by name + country.

    Honest counts only — there is NO score. Each row reports the number of
    DISTINCT articles the place appears in (``articles``) and the summed
    in-article occurrence count (``mentions``), ordered by article spread.
    ``lat``/``lon`` carry the gazetteer coordinate when the place is known
    (``null`` otherwise — no fabricated position; ``placed`` counts how many
    rows are mappable). The ``country`` filter selects places LOCATED in that
    country (the place's own ISO-2), not the source's country. Names are lexical
    surface forms the extractor does not disambiguate beyond a source-country
    hint, so every figure is DEDUCED from text, never a confirmed location.
    ``coverage_articles`` states the denominator: how many articles carry any
    place extraction at all.
    """
    k = kind if kind in ("city", "country") else None
    since = date.today() - timedelta(days=days) if days else None
    cc = country.lower() if country else None

    def _scoped(query):
        query = query.filter(not_counted(ArticleMentionedPlace.article_id))  # R831: the figures and the coverage denominator alike
        if k:
            query = query.filter(ArticleMentionedPlace.kind == k)
        if cc is not None:
            query = query.filter(ArticleMentionedPlace.country == cc)
        if since is not None:
            query = query.join(Article, Article.id == ArticleMentionedPlace.article_id)
            query = query.filter(Article.published_at >= since)
        return query

    arts_expr = func.count(func.distinct(ArticleMentionedPlace.article_id))
    men_expr = func.sum(ArticleMentionedPlace.mentions)
    q = _scoped(
        session.query(
            ArticleMentionedPlace.name,
            ArticleMentionedPlace.country,
            ArticleMentionedPlace.kind,
            func.max(ArticleMentionedPlace.lat),
            func.max(ArticleMentionedPlace.lon),
            arts_expr.label("arts"),
            men_expr.label("m"),
        )
    ).group_by(
        ArticleMentionedPlace.name,
        ArticleMentionedPlace.country,
        ArticleMentionedPlace.kind,
    )
    if min_articles > 1:
        q = q.having(arts_expr >= min_articles)
    if placed_only:
        # Row 398: a map asks for places it can draw. Filtered AFTER the limit, a place
        # the gazetteer does not know took one of the ``limit`` slots and the map drew
        # fewer points while more drawable places existed.
        q = q.having(func.max(ArticleMentionedPlace.lat).isnot(None)).having(
            func.max(ArticleMentionedPlace.lon).isnot(None)
        )
    total = int(session.query(func.count()).select_from(q.subquery()).scalar() or 0)
    rows = q.order_by(arts_expr.desc(), men_expr.desc()).limit(limit).all()

    coverage = (
        _scoped(session.query(func.count(func.distinct(ArticleMentionedPlace.article_id)))).scalar()
        or 0
    )

    placed = 0
    places = []
    for name, pcc, pkind, lat, lon, arts, m in rows:
        mappable = lat is not None and lon is not None
        if mappable:
            placed += 1
        places.append(
            {
                "name": name,
                "country": pcc,
                "kind": pkind,
                "lat": lat,
                "lon": lon,
                "articles": int(arts or 0),
                "mentions": int(m or 0),
            }
        )
    return {
        "count": len(places),
        "total": total,
        "truncated": total > len(places),
        "placed_only": placed_only,
        "kind": k,
        "days": days,
        "country": cc,
        "min_articles": min_articles,
        "coverage_articles": int(coverage),
        "placed": placed,
        "method": (
            "Place names deduced from article text at ingest (extractor "
            "lexical-v1), aggregated by name + ISO-2 country. Coordinates come "
            "from the city/country gazetteer (null when unknown — no fabricated "
            "position). Figures are distinct-article spread and summed in-text "
            "mentions; there is no score."
        ),
        "caveat": "Deduced from text, never confirmed.",
        "places": places,
    }


# --------------------------------------------------------------------------- #
#  Layered keyword graph (maintainer-ruled 2026-06-10): keyword ↔ two-hop
#  relatives → families → super-groups. Every edge is real article
#  co-occurrence; every level states its method. Bounded by construction.
# --------------------------------------------------------------------------- #
def _article_set(session, normalized_terms: list[str], *, cap: int = 4000) -> set[int]:
    """Distinct article ids mentioning ANY of the given normalized terms."""
    if not normalized_terms:
        return set()
    rows = (
        session.query(KeywordMentionRead.article_id)
        .join(Keyword, Keyword.id == KeywordMentionRead.keyword_id)
        .filter(
            Keyword.normalized_term.in_(normalized_terms),
            not_a_stand_in_article_id(KeywordMentionRead.article_id),
            not_counted(KeywordMentionRead.article_id),  # R831: the graph's overlap edges are counts
        )
        .distinct()
        .limit(cap)
        .all()
    )
    return {a for (a,) in rows}


def _overlap_edges(nodes: list[dict], sets: dict[str, set[int]], *, min_overlap: int = 2) -> list[dict]:
    edges = []
    ids = [n["id"] for n in nodes]
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            ov = len(sets.get(ids[i], set()) & sets.get(ids[j], set()))
            if ov >= min_overlap:
                edges.append({"a": ids[i], "b": ids[j], "weight": ov})
    edges.sort(key=lambda e: -e["weight"])
    return edges[: max(3 * len(nodes), 60)]  # keep the picture legible, not a hairball


# --- Keyword-graph bounding (Item 8, field-test 2026-07-08) ------------------- #
#
# ``GET /api/insights/graph?level=keyword&term=…&hops=2`` fanned out ~6 associations()
# calls (hop-1 + the top hop-2 relatives) over a 974K-keyword corpus and blew past the
# request deadline (60s -> 503 -> a broken frontend). These caps make the work BOUNDED
# regardless of corpus size; whenever a cap actually truncates the result the payload
# DISCLOSES it (a ``bounded`` flag + a disclosure appended to the visible caveat), never a
# silent truncation. The associations() batch-optimization (n_b via the maintained
# article_count counter, one Keyword IN, ZERO per-co-keyword COUNT(DISTINCT)/session.get)
# is inherited unchanged; on top we (a) compute the corpus-total denominator ONCE and
# thread it into every call (it was recomputed once per associations() call), and (b) bound
# each term's article set so a high-frequency seed can't drag the whole build past budget.
def _graph_int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


# Per-term article sample: a term in more than this many articles has its co-occurrence
# computed over a DETERMINISTIC, time-spanning sample (bounds each associations() call so
# the whole build stays bounded no matter how frequent the seed is). Kept at 900 so the
# sampled set fed to co_rows' ``article_id.in_(...)`` stays UNDER SQLite's 999 bound-variable
# cap — the repo-wide invariant (cf. latest.py:_SQL_IN_CHUNK=900, the *_IN_CHUNK modules); a
# larger value would risk "too many SQL variables" (an OperationalError -> 500) on a build
# with the historical 999 limit, for exactly the high-frequency seeds this feature targets.
GRAPH_ARTICLE_CAP = _graph_int_env("OO_GRAPH_ARTICLE_CAP", 900)
# Hop-2 branches: relatives of the strongest hop-1 relatives to expand (was hardcoded 5).
GRAPH_HOP2_PARENTS = _graph_int_env("OO_GRAPH_HOP2_PARENTS", 4)
# Hard cap on total edges kept (the strongest by co-occurrence) — keeps the picture legible.
GRAPH_MAX_EDGES = _graph_int_env("OO_GRAPH_MAX_EDGES", 160)


def _label_fields(row: dict) -> dict:
    """The keyword-label fields of ``row`` that carry something (:data:`_LABEL_FIELDS`)."""
    return {k: row[k] for k in _LABEL_FIELDS if row.get(k) not in (None, "", [], {})}


def _label_graph_nodes(session, nodes: list[dict], rows: dict[str, dict], target_lang: str | None) -> None:
    """Stamp the keyword LABEL fields onto a keyword-level graph's nodes (re-walk M-3/M-5).

    The Explore mind map drew every node as its bare stored term, so a French reader saw
    ``избирателей`` with no "in Russian" beside it while every keyword list around it said
    so. ``rows`` maps a node id to the association row it came from; each goes through the
    same ladder and mention-language count a keyword list uses (:func:`corpus_keywords`),
    and the answer is copied onto the node. The node's ``id``/``label`` stay the original
    term: the edges and the reader's click key on them. A merged RING row keeps no
    ``language_breakdown`` here: the one it carries counts co-occurrences with the seed, and
    the hover would present it as mentions.
    """
    tl = (target_lang or "").strip().casefold()
    if not tl or not nodes:
        return
    labelled: list[tuple[dict, dict]] = []
    for n in nodes:
        src = rows.get(n["id"])
        if src is None:
            continue
        row = {
            "term": src.get("term") or n["id"],
            "normalized": src.get("normalized") or _normalize(n["id"]),
            "kind": src.get("kind"),
        }
        if src.get("ring_id"):
            row["ring_id"] = src["ring_id"]
        labelled.append((n, row))
    solo = sorted({row["normalized"] for _n, row in labelled if not row.get("ring_id")})
    stored_lang: dict[str, str | None] = {}
    for i in range(0, len(solo), _IN_CHUNK):
        chunk = solo[i : i + _IN_CHUNK]
        stored_lang.update(
            session.query(Keyword.normalized_term, Keyword.language)
            .filter(Keyword.normalized_term.in_(chunk))
            .all()
        )
    rs = [row for _n, row in labelled]
    _annotate_translations(rs, tl, stored_lang, _tentative_for(session, rs, tl))
    annotate_label_languages(session, rs, tl)
    for n, row in labelled:
        n.update(_label_fields(row))


#: The keyed halves of the keyword graph's caveat (re-walk M-10): the constant sentence is
#: its own locale key, and the bounded view's disclosure is a frame with its three caps, so
#: the Explore hint renders both in the reader's language rather than as one English line.
_GRAPH_BOUNDED_FRAME = (
    "Bounded view for responsiveness: up to {nodes} nodes, {branches} hop-2 branches, "
    "≤{articles} articles sampled per term. Narrow the term or the time window for a finer view."
)


def layered_graph(
    session,
    *,
    level: str = "keyword",
    term: str | None = None,
    hops: int = 2,
    limit_nodes: int = 36,
    days: int | None = None,
    start=None,
    end=None,
    hop2_parents: int | None = None,
    article_cap: int | None = None,
    max_edges: int | None = None,
    time_budget_s: float | None = None,
    target_lang: str | None = None,
) -> dict:
    """One zoom level of the keyword graph: keyword (≤2 hops) / family / supergroup.

    The keyword level is BOUNDED (Item 8): the corpus-total PMI denominator is computed
    ONCE and threaded into every associations() call; each term's article set is sampled to
    ``article_cap`` (deterministic, time-spanning — no recency bias); the hop-2 fan-out is
    ``hop2_parents`` branches; nodes are capped at ``limit_nodes`` and edges at
    ``max_edges``; an optional ``time_budget_s`` stops expanding to hop-2 once the wall
    clock exceeds it, returning the hop-1 graph already built. Any cap that truncates the
    result sets ``bounded`` and appends a visible disclosure to ``caveat`` — never a silent
    cut. ``None`` for a cap means "use the module default".

    ``target_lang`` (re-walk M-3/M-5) gives the keyword and family nodes the label fields
    a keyword list carries, so the map draws a foreign word tagged ("in Russian") or
    translated, the way every other keyword surface does."""
    hop2_parents = GRAPH_HOP2_PARENTS if hop2_parents is None else hop2_parents
    article_cap = GRAPH_ARTICLE_CAP if article_cap is None else article_cap
    max_edges = GRAPH_MAX_EDGES if max_edges is None else max_edges
    if level == "keyword":
        if not term:
            return {"level": level, "nodes": [], "edges": [], "error": "term required"}
        t0 = time.monotonic()
        bounded = False
        # Window resolution mirrors associations() so the corpus total we compute ONCE below
        # uses the SAME window the calls will use (byte-identical PMI to the un-bounded path).
        if days and not start:
            start = date.today() - timedelta(days=days)
        # The PMI corpus denominator, computed ONCE (was recomputed inside every call).
        corpus_total = pmi_total.corpus_article_total(session, start, end)  # row 543: the same count, reused while unchanged
        hidden_predicate = _hidden_predicate()  # row 578: the filter settings read once for every call below
        base = associations(
            session, term, limit=12, group=True, days=days, start=start, end=end,
            corpus_total=corpus_total, article_cap=article_cap, hidden_predicate=hidden_predicate,
        )
        bounded = bounded or bool(base.get("articles_bounded"))
        center = (base.get("resolved") or {}).get("term", term)
        nodes = [{"id": center, "label": center, "kind": "keyword", "center": True, "size": 13}]
        # node id -> the row it was drawn from, for the label fields (M-3/M-5)
        label_rows: dict[str, dict] = {center: base.get("resolved") or {"term": center}}
        edges, seen = [], {center}
        for p in base.get("pairs", []):
            if len(nodes) >= limit_nodes:
                bounded = True  # more hop-1 relatives than the node cap allows
                break
            if p["term"] in seen:
                continue
            seen.add(p["term"])
            label_rows[p["term"]] = p
            nodes.append(
                {
                    "id": p["term"],
                    "label": p["term"],
                    "kind": "keyword",
                    "size": p.get("cooccur", 1),
                    "members": p.get("members", []),
                    "pmi": p.get("pmi"),
                }
            )
            edges.append({"a": center, "b": p["term"], "weight": p.get("cooccur", 1), "pmi": p.get("pmi")})
        if hops >= 2:
            for p in base.get("pairs", [])[:hop2_parents]:  # relatives of the strongest relatives
                if len(nodes) >= limit_nodes:
                    bounded = True
                    break
                if time_budget_s is not None and (time.monotonic() - t0) > time_budget_s:
                    # Out of budget: return the hop-1 graph already built rather than push
                    # into another heavy call and risk the hard deadline (never a 503).
                    bounded = True
                    break
                second = associations(
                    session, p["term"], limit=4, group=True, days=days, start=start, end=end,
                    corpus_total=corpus_total, article_cap=article_cap, hidden_predicate=hidden_predicate,
                )
                bounded = bounded or bool(second.get("articles_bounded"))
                for p2 in second.get("pairs", []):
                    if len(nodes) >= limit_nodes:
                        bounded = True
                        break
                    if p2["term"] not in seen:
                        seen.add(p2["term"])
                        label_rows[p2["term"]] = p2
                        nodes.append(
                            {
                                "id": p2["term"],
                                "label": p2["term"],
                                "kind": "keyword",
                                "hop": 2,
                                "size": p2.get("cooccur", 1),
                                "pmi": p2.get("pmi"),
                            }
                        )
                    edges.append(
                        {"a": p["term"], "b": p2["term"], "weight": p2.get("cooccur", 1), "pmi": p2.get("pmi")}
                    )
        if len(edges) > max_edges:
            # Keep the strongest edges by co-occurrence (deterministic); disclose the cut.
            edges = sorted(edges, key=lambda e: -(e.get("weight") or 0))[:max_edges]
            bounded = True
        _label_graph_nodes(session, nodes, label_rows, target_lang)
        caveat = "Association is not causation; PMI on small samples is noisy."
        out = {
            "level": level,
            "term": center,
            "nodes": nodes,
            "edges": edges,
            "method": "PMI/co-occurrence association, two hops (relatives, and their relatives)",
            "caveat": caveat,
            "caveat_i18n": caveat,
        }
        if bounded:
            out["bounded"] = True
            dvars = {"nodes": limit_nodes, "branches": hop2_parents, "articles": article_cap}
            out["disclosure"] = _GRAPH_BOUNDED_FRAME.format(**dvars)
            out["disclosure_i18n"] = _GRAPH_BOUNDED_FRAME
            out["disclosure_vars"] = dvars
            # Surface it in the field the frontend already renders (visible-by-default).
            out["caveat"] = caveat + " " + out["disclosure"]
        return out

    if level == "family":
        top = top_terms(session, limit=limit_nodes, group=True, days=days, target_lang=target_lang)
        fams = top.get("terms", [])[:limit_nodes]
        nodes, sets = [], {}
        for f in fams:
            members = [m.get("normalized") for m in f.get("members", []) if m.get("normalized")] or [
                f.get("normalized")
            ]
            fid = f.get("normalized") or f.get("term")
            nodes.append(
                {
                    "id": fid,
                    "label": f.get("term"),
                    "kind": "family",
                    "size": f.get("mentions", 1),
                    "members": [m.get("term") for m in f.get("members", [])][:8],
                    **_label_fields(f),
                }
            )
            sets[fid] = _article_set(session, members[:3])
        return {
            "level": level,
            "nodes": nodes,
            "edges": _overlap_edges(nodes, sets),
            "method": "shared-article overlap between keyword FAMILIES (top members each)",
            "caveat": "Families group surface forms of one entity; overlap counts articles, not causation.",
            # Row 422 P6: the corpus-wide node sizes come from the maintained counters, so their basis travels.
            **({} if days else {"counts": _counter_basis(session)}),
        }

    if level == "supergroup":
        from src.database.models import KeywordSuperGroup

        sgs = session.query(KeywordSuperGroup).order_by(KeywordSuperGroup.name).all()
        nodes, sets = [], {}
        for sg in sgs:
            members = [m.normalized_term for m in sg.members][:6]
            sid = f"sg:{sg.id}"
            nodes.append(
                {
                    "id": sid,
                    "label": sg.name,
                    "kind": "supergroup",
                    "size": max(len(members), 1) * 5,
                    "members": members,
                }
            )
            sets[sid] = _article_set(session, members)
        # Context: the top unassigned families, so super-groups sit in the landscape.
        assigned = {m for n in nodes for m in n["members"]}
        for f in top_terms(session, limit=10, group=True, target_lang=target_lang).get("terms", []):
            fid = f.get("normalized") or f.get("term")
            if fid in assigned or any(n["id"] == fid for n in nodes):
                continue
            nodes.append(
                {
                    "id": fid, "label": f.get("term"), "kind": "family", "size": f.get("mentions", 1),
                    **_label_fields(f),
                }
            )
            sets[fid] = _article_set(session, [fid])
        return {
            "level": level,
            "nodes": nodes,
            "edges": _overlap_edges(nodes, sets, min_overlap=1),
            "method": "shared-article overlap between SUPER-GROUPS (curated groups of families); top unassigned families shown for context",
            "caveat": "Super-groups are the user's own curation; overlap counts articles, not causation.",
            "counts": _counter_basis(session),
        }

    return {"level": level, "nodes": [], "edges": [], "error": f"unknown level {level!r}"}
