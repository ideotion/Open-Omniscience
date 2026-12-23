"""
Standing source AUDITOR (Part-1 Phase 1) — the one-shot quality DIAGNOSTIC generalized into a
continuous, in-app quality gate. FLAG-ONLY this session (ruling Q2a): the auto-demote machinery is
built but ships DEFAULT-OFF, activation gated on the operator's Phase-0 calibration.

THE LOAD-BEARING REFRAME (binding): this audits EXTRACTION VALIDITY / content-vs-non-content, NEVER
editorial merit. "Failing" = *this source's scrapes are systematically not usable articles* (paywall
stubs, nav/index pages, consent walls, wrong-DOM extraction), NEVER "terse or unfamiliar prose" —
which is legitimate variety and is exactly what a naive length/structure auditor would wrongly cut.

Honesty by construction (the project's spec): NO blended score — a source's STATUS is the categorical
rollup of its LIST of failing criteria, each carried with its value + the cohort baseline + n. Every
criterion is corpus-relative to the source's SAME-LANGUAGE cohort (robust median+MAD/percentiles);
a cohort below a floor gets NO baseline (said honestly). Count-only over the corpus (reuses the
source_quality collectors — never the SQLCipher codec column-order trap). Actions are reversible
(``enabled=false`` + a recorded reason, never a delete). A per-region flag-distribution self-audit
protects the de-US-centring investment; a maintainer allowlist caps a trusted atypical source.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from src.analytics import source_quality as sq
from src.database.models import Source
from src.database.outlet import OutletMap
from src.shared import walk_no_score

SCHEMA = "oo-source-audit-1"

# --- tunables (the "agreed policy" — VISIBLE + configurable; no absolute magic thresholds, all
#     cohort-relative except the two structural floors) ---------------------------------------- #
MIN_SOURCE_ARTICLES = 20   # a source below this has too few articles to audit (reported, not judged)
SOURCE_COHORT_FLOOR = 8    # a language cohort of fewer sources than this gets no criterion baseline
COHORT_ARTICLE_FLOOR = sq.COHORT_FLOOR  # the per-article baseline floor (reused from source_quality)
TAIL_P = 90                # a per-source value beyond its cohort's p90/p10 fails that criterion
# ABSOLUTE floor for an EXTRACTION-FAILURE criterion (pathology = furniture repetition). A source
# whose articles are >= this fraction nav-DOM furniture-repetition is a broken scrape in ABSOLUTE
# terms, so it is caught even when the cohort-relative tail cannot see it — the crucial case where a
# whole same-language cohort is degrading (a scraper regression) or is below the floor, which would
# otherwise let the WORST sources sit AT the robust p90 and escape (the nearest-rank tail trap).
# NEVER applied to the soft/style-ambiguous criteria: an absolute short/outlier/furniture floor would
# flag legitimate terse or atypical prose (the reframe forbids it).
PATHOLOGY_ABS_FLOOR = 0.5

# RULED 2026-09-15 (Q1107 = a): KEEP 0.5, RECORD IT AS UNREACHABLE, AND LET THE MEASURED
# CRITERIA DECIDE. The field bundle of 2026-08-02 is the measurement: all 63 sources the
# report called "failing" were flagged by the cohort tail, every one of them at a
# pathology_rate BELOW this floor by two to three orders of magnitude — aljazeera.net at
# 0.0010, ladepeche.fr at 0.0023, nicematin.com at 0.0005 (ONE article in 1,992). Not one
# source in that corpus reached 0.5, and none is expected to: half a source's articles being
# nav-DOM furniture repetition is a catastrophe, not a degradation.
#
# So it is kept as the RARE-CATASTROPHE DETECTOR it always was, and the panel SAYS it has
# never fired in the field rather than presenting it as a live threshold. Lowering it to
# something that fires would be inventing a number to make a control look busy; removing it
# would give up the one guard that survives a wholly-degraded cohort. B6 answers the real
# gap — that pathology was the ONLY extraction-failure criterion — by adding a second
# MEASURED one beside it.
PATHOLOGY_ABS_FLOOR_STATUS: dict[str, Any] = {
    "value": PATHOLOGY_ABS_FLOOR,
    "reachable_in_the_field": False,
    "measured": (
        "2026-08-02 field bundle: 63 sources reported failing, every one flagged by the "
        "cohort tail at a pathology_rate below 0.0025 — the highest observed was 0.0023. "
        "Nothing reached 0.5."
    ),
    "kept_because": (
        "It is the only guard that still fires when a whole same-language cohort is "
        "degrading, which is exactly when the cohort tail goes blind. A rare-catastrophe "
        "detector that never fires in a healthy corpus is doing its job."
    ),
}

# MINIMUM EVIDENCE for the extraction-failure criterion to fire from the COHORT TAIL.
#
# The tail test is `value > cohort p90`, and for pathology_rate a healthy cohort's p90 is
# exactly 0.0 -- the overwhelming majority of sources have NO furniture-repetition at all.
# So `> p90` reduces to `> 0`, and ANY single pathological article puts a source in the
# "tail". Because this criterion is the extraction-failure signature, `derive_status` then
# escalates it to degraded (alone) or failing (with any soft flag).
#
# Field bundle 2026-08-02: ALL 63 sources reported "failing" were flagged this way, every
# one of them at a pathology_rate BELOW its own absolute floor -- aljazeera.net at 0.0010,
# ladepeche.fr at 0.0023, nicematin.com at 0.0005 (ONE article in 1,992). The report's
# headline was 63 failing / 71 degraded and not one was an extraction failure.
#
# This is the twin of the tail-blindness lesson that put PATHOLOGY_ABS_FLOOR here: that one
# fixed the direction where a DEGRADED cohort hides a broken source; this is the direction
# where a PERFECTLY CLEAN cohort (zero spread, p90 == mad == 0) turns noise into a verdict.
# A rate cannot tell 1 bad article in 1,992 from 600 in 1,200, so the guard is on the raw
# COUNT: below this many pathological articles there is no signature to see, only articles.
#
# Deliberately NOT applied to `abs_hit`: a source at or above the absolute floor is flagged
# on its own evidence whatever its cohort does, which is the property that lesson bought.
_MIN_PATHOLOGY_ARTICLES = 5

# The criteria panel. Each is EXTRACTION-VALIDITY, corpus-relative, and marked whether it is a
# high-confidence EXTRACTION-FAILURE signature (the only kind that can drive auto-demote — never
# structural style). ``bad`` is the tail direction that indicates a problem.
CRITERIA: tuple[dict, ...] = (
    {"name": "outlier_rate", "bad": "high", "extraction_failure": False,
     "desc": "fraction of the source's (segmented-language) articles whose keyword-stat ratios sit "
             "in their cohort tail — a proxy for degenerate extraction, but atypical-legit sources "
             "also run high, so this alone is a WATCH flag, never failing."},
    {"name": "pathology_rate", "bad": "high", "extraction_failure": True,
     "abs_floor": PATHOLOGY_ABS_FLOOR, "evidence_key": "pathology_articles",
     "desc": "fraction with the furniture-repetition pathology (high mention_density + low "
             "type_token + high single_kw_dominance) — the nav-DOM 'Share Now x30' signature."},
    # B6 (2026-09-15): THE SECOND EXTRACTION-FAILURE CRITERION, and the reason it is this one
    # rather than a new invention — the 2026-08-03 field measurement put 415 of 675 pre-label
    # hits on `high_link_density`, most of the discriminating power in the export, at no
    # decrypt cost. Q1107 asks the MEASURED criteria to decide; this is the measured one.
    #
    # NO ABSOLUTE FLOOR, deliberately and statedly. Pathology has 0.5 because a catastrophe
    # level was argued for it; nobody has measured what fraction of a source's articles being
    # link-dense constitutes a broken scrape, and picking a number here to match pathology's
    # would be a fabricated threshold wearing a measured criterion's clothes. It fires from
    # the cohort tail, under the same minimum-evidence guard, and the panel says so.
    #
    # R844 (row 449, 2026-11-28): CORROBORATING ONLY. The field analysis (#2418) found this
    # criterion alone disqualifying about 100 mainstream outlets per re-checking instance: a
    # newsroom that links its sources reads as link-dense. It keeps its evidence guard and its
    # record, and it still corroborates the pathology signature into `failing`, but on its own
    # (or with soft signals only) it never passes `watch`, so it can never disqualify a source.
    {"name": "link_density_rate", "bad": "high", "extraction_failure": True,
     "corroborates_only": True,
     "abs_floor": None, "evidence_key": "link_dense_articles",
     "desc": "fraction of the source's articles whose outbound-link density crosses the "
             "shipped threshold (external links per word) — the link-farm / nav-index "
             "extraction signature, measured from link counts alone."},
    {"name": "furniture_share", "bad": "high", "extraction_failure": False,
     "desc": "fraction of the source's top-12 keywords that are cross-source furniture (DF-ubiquity)."},
    {"name": "language_mismatch_rate", "bad": "high", "extraction_failure": False,
     "desc": "fraction of the source's articles whose language differs from its asserted "
             "Source.language — a wrong-DOM / wrong-page extraction signal."},
    {"name": "short_article_rate", "bad": "high", "extraction_failure": False,
     "desc": "fraction of the source's SEGMENTED articles below its cohort's low word-count tail — "
             "a nav/stub CORROBORATOR (script-aware: unsegmented articles are excluded, never "
             "penalised for word_count). SOFT on its own: terse/brief-wire prose is legitimate "
             "variety, so short alone is only a watch — it drives 'failing' ONLY when it corroborates "
             "the pathology (furniture-repetition) extraction-failure signature."},
)
_CRIT_NAMES = tuple(c["name"] for c in CRITERIA)
_EXTRACTION_FAILURE_CRIT = frozenset(c["name"] for c in CRITERIA if c["extraction_failure"])
# R844: extraction-failure criteria that may only corroborate a primary signature, never stand as one.
_CORROBORATING_ONLY_CRIT = frozenset(c["name"] for c in CRITERIA if c.get("corroborates_only"))

STATUSES = ("healthy", "watch", "degraded", "failing")


@dataclass
class SourceAudit:
    source_id: int
    domain: str | None
    language: str | None
    region: str | None
    article_count: int
    metrics: dict[str, float] = field(default_factory=dict)      # raw per-source values
    failing_criteria: list[dict] = field(default_factory=list)   # value + baseline + n per failure
    status: str = "healthy"
    allowlisted: bool = False


# --------------------------------------------------------------------------- #
# Per-source count-only metric aggregation (reuses the source_quality collectors)
# --------------------------------------------------------------------------- #

def cohort_from_stats(stats: Iterable[sq.ArticleStat]) -> dict:
    """The two ARTICLE-level cohort statistics ``per_source_metrics`` judges against, split out
    so they can be computed once over the whole corpus and reused (S5.1). PURE.

    ``baselines`` -- robust per-language baselines for the four count-only ratios.
    ``lang_short_cut`` -- the per-language p10 word count (segmented articles only; a cohort
    below the floor gets ``None``, said honestly, rather than a cut derived from too little).
    """
    baselines = sq.build_baselines(stats, floor=COHORT_ARTICLE_FLOOR)
    lang_wcs: dict[str, list[int]] = {}
    for s in stats:
        if not s.unsegmented and s.word_count is not None:
            lang_wcs.setdefault(s.language, []).append(s.word_count)
    lang_short_cut: dict[str, float | None] = {}
    for lang, wcs in lang_wcs.items():
        rs = sq.robust_stats([float(w) for w in wcs])
        lang_short_cut[lang] = rs["p10"] if rs["n"] >= COHORT_ARTICLE_FLOOR else None
    return {"baselines": baselines, "lang_short_cut": lang_short_cut}


def per_source_metrics(
    session: Session, *, source_ids: set[int] | None = None,
    cohort: dict | None = None,
    stats: Iterable[sq.ArticleStat] | None = None,
    should_pause: Callable[[], bool] | None = None,
    since: datetime | None = None,
    article_scope: set[int] | None = None,
    per_source_recent: int | None = None,
) -> dict[int, dict]:
    """Count-only per-source extraction-validity metrics, derived from the shipped source_quality
    collectors (no article-content decrypt). Returns ``{source_id: {metrics..., language, region,
    article_count, dominant_lang}}``. UNSEGMENTED articles are excluded from the word-count and
    keyword-ratio criteria (script-aware) but still counted in article_count + language_mismatch.

    ``source_ids`` + ``cohort`` are the S5.1 split: judge a handful of sources against a
    cohort computed ONCE over the whole corpus, instead of re-reading the corpus per batch.
    Passing ``source_ids`` without a ``cohort`` raises rather than answering.

    QUARANTINED ARTICLES ARE EXCLUDED, inherited from ``collect_article_stats`` (F4,
    2026-08-03): an article the article gate already condemned as a non-article must not count
    toward its SOURCE's extraction verdict. Two gates sharing an input and disagreeing about it
    is precisely what a single settings panel makes visible and two panels hide.

    The PROVENANCE exemption that the quality REPORT applies is deliberately NOT applied here.
    It would be a different and much larger change than it looks: a source missing from this
    dict is "no evidence to judge" (the 2026-07-23 zero-evidence rule), so exempting the
    synthetic ``hazard.*``/``law.*`` sources would make them permanently unqualifiable, and
    ``select_sources`` admits only qualified sources -- a collection-eligibility change, from a
    finding that was about a distorted BASELINE and a misleading report. Their verdicts were
    never at risk either way (they carry zero pathological articles, and auto-demote is
    default-off), so there is nothing here to fix in a hurry and a real way to get it wrong.
    """
    # ``stats`` lets a caller that has ALREADY scanned pass its rows in. Without it the
    # freeze below scanned the whole corpus TWICE -- once for the article-level cohort and
    # once here -- which the once-per-run statement count caught immediately: 2, not 1.
    if stats is None and source_ids is None and since is None and per_source_recent is None:
        # The whole history (the Sources report): held as flat columns, never as one
        # ArticleStat object per article (row 1291; the same read as frozen_cohort's, row 1115).
        # A scoped or windowed read keeps the list, whose order its tie-breaks were built on.
        stats = sq.collect_article_columns(session, should_pause=should_pause)
    elif stats is None:
        stats = sq.collect_article_stats(
            session, source_ids=source_ids, should_pause=should_pause, since=since,
            per_source_recent=per_source_recent,
        )
        if per_source_recent is not None and source_ids is not None and article_scope is None:
            # The link read follows the stats: exactly the articles that were kept.
            article_scope = {s.article_id for s in stats}
    if cohort is None:
        # No frozen cohort -> derive it from THESE stats, which is only meaningful over the
        # whole corpus. A caller that scopes the scan and supplies no cohort would be judging
        # a handful of sources against a baseline made of themselves, so it is refused rather
        # than answered: a cohort of the accused is the fabricated-baseline defect.
        if source_ids is not None:
            raise ValueError(
                "a scoped per_source_metrics needs a frozen cohort -- deriving the baseline "
                "from the scoped sources alone would judge them against themselves"
            )
        cohort = cohort_from_stats(stats)
    baselines = cohort["baselines"]
    lang_short_cut = cohort["lang_short_cut"]
    # Only the two id sets are kept, never the list of outlier records (one dict each, for every
    # outlier of the corpus when the cohort is whole; row 1115).
    outlier_ids: set[int] = set()
    pathology_ids: set[int] = set()
    for o in sq.iter_outliers(stats, baselines, floor=COHORT_ARTICLE_FLOOR):
        outlier_ids.add(o["article_id"])
        if o.get("pathology_furniture_repetition"):
            pathology_ids.add(o["article_id"])
    # B6's second extraction-failure signal. Scoped with the scan for the same reason the
    # source metadata below is: this runs per batch, and reading every link row in the corpus
    # each time is the same defect one table over. It is a COUNT query on article_links plus a
    # word-count read -- no content decrypt, which is the property that made this signal worth
    # promoting from a sampling hint to a criterion.
    # ``article_scope`` is the bounded-sample case (FD03 b): the stats cover a sample of
    # articles, so the link read covers exactly those and never the corpus's link table.
    link_dense_ids = sq.link_dense_article_ids(
        session, source_ids=source_ids, since=since, article_ids=article_scope,
    )

    # source metadata + regions (scoped with the scan -- the catalog is tens of thousands of
    # rows and reading all of them per batch is the same defect one table over)
    meta_q = session.query(Source.id, Source.domain, Source.language, Source.region)
    if source_ids is not None:
        meta_q = meta_q.filter(Source.id.in_(sorted(source_ids)))
    src_meta = {int(sid): (dom, lang, reg) for sid, dom, lang, reg in meta_q}

    per: dict[int, dict] = {}
    for s in stats:
        sid = s.source_id
        if sid is None:
            continue
        d = per.setdefault(sid, {
            "n": 0, "n_segmented": 0, "outliers": 0, "pathology": 0, "short": 0,
            "link_dense": 0, "lang_counts": {}, "langs_seen": set(),
        })
        d["n"] += 1
        d["lang_counts"][s.language] = d["lang_counts"].get(s.language, 0) + 1
        d["langs_seen"].add(s.language)
        if s.article_id in outlier_ids:
            d["outliers"] += 1
        if s.article_id in pathology_ids:
            d["pathology"] += 1
        if s.article_id in link_dense_ids:
            d["link_dense"] += 1
        if not s.unsegmented:
            d["n_segmented"] += 1
            cut = lang_short_cut.get(s.language)
            if cut is not None and s.word_count is not None and s.word_count < cut:
                d["short"] += 1

    out: dict[int, dict] = {}
    for sid, d in per.items():
        domain, src_lang, region = src_meta.get(sid, (None, None, None))
        dominant_lang = max(d["lang_counts"], key=lambda k: d["lang_counts"][k]) if d["lang_counts"] else None
        src_base = sq._base_lang(src_lang) if src_lang else None
        # language mismatch: an article's dominant-script language differs from the source's asserted
        # language. Only meaningful when the source declares a language.
        mism = 0
        if src_base:
            for lang, c in d["lang_counts"].items():
                if lang != src_base and lang != "unknown":
                    mism += c
        n = d["n"]
        nseg = d["n_segmented"]
        out[sid] = {
            "domain": domain, "language": src_lang, "region": region,
            "article_count": n, "dominant_lang": dominant_lang or src_base or "unknown",
            "outlier_rate": round(d["outliers"] / nseg, 4) if nseg else 0.0,
            "pathology_rate": round(d["pathology"] / n, 4) if n else 0.0,
            # The RAW count behind pathology_rate. A rate alone cannot tell 1 bad article
            # in 1,992 from 600 in 1,200, and the cohort-tail test cannot either when the
            # cohort's p90 is 0.0 -- see _MIN_PATHOLOGY_ARTICLES.
            "pathology_articles": d["pathology"],
            # B6. The denominator is ALL articles. The numerator (link_dense_article_ids)
            # leaves out articles in an unsegmented language, stated or deduced (row 110),
            # because their word count is not a count of words; so a zh/ja/th source's rate
            # reads low here rather than being measured.
            "link_density_rate": round(d["link_dense"] / n, 4) if n else 0.0,
            # The raw count behind it, for the same reason pathology carries one: a rate
            # cannot tell 1 link-dense article in 1,992 from 600 in 1,200.
            "link_dense_articles": d["link_dense"],
            "language_mismatch_rate": round(mism / n, 4) if (n and src_base) else 0.0,
            "short_article_rate": round(d["short"] / nseg, 4) if nseg else 0.0,
        }
    return out


def frozen_cohort(
    session: Session, *, should_pause: Callable[[], bool] | None = None,
    with_furniture: bool = True, min_articles: int = MIN_SOURCE_ARTICLES,
    since: datetime | None = None,
    sample_articles: int | None = None,
) -> dict:
    """Every COHORT statistic a qualification verdict is measured against, computed ONCE over
    the whole corpus so a batch of candidates does not re-read it (S5.1).

    Measured before this existed: ``per_source_metrics`` alone held ~131.8 MiB of Python per
    call (a 17.1 MiB aggregate dict, a 75.0 MiB ``ArticleStat`` list at 669 B each, 39.7 MiB
    of per-source dicts) plus the connection's page cache -- **once per batch of 20**, from
    both the bulk job and the per-pass ride-along. The candidates' own metrics are cheap; it
    was always the cohort that cost, and a cohort does not change per batch.

    WHAT THIS CHANGES, stated rather than buried: a batch is judged against a baseline up to
    one run old. That is why ``CRITERIA_VERSION`` is bumped -- an attempt row must not read as
    though it were judged the old way. It is also why the numbers below travel with the
    result: ``token`` says which corpus state the baseline reflects and ``articles`` how much
    of it, so a stale verdict is visible rather than inferred.

    ``with_furniture=False`` skips the cross-source fingerprint DF, which is the expensive
    half (one ``corpus_keywords`` per source over a bounded sample). A caller that skips it
    gets ``furniture_df: None``, and every share then reads 0.0 -- the same honest zero
    ``audit_sources`` already publishes when it declines that layer.

    ``min_articles`` MUST match the threshold the consumer will judge at, and is recorded in
    the result so a mismatch can be refused instead of silently answered. It decides WHICH
    sources form the cohort, so a cut frozen at one threshold is a different baseline from a
    cut frozen at another -- the qualification gate judges at ``TRIAL_MIN_ARTICLES`` (1) and
    the report at ``MIN_SOURCE_ARTICLES`` (20). The parity twin caught this on its first run:
    frozen at 20 against a fixture of 4-article sources, the cut was EMPTY, so three soft
    criteria silently stopped being flaggable.

    ``sample_articles`` (FD03 option b, 2026-09-29) builds the SAME statistics from the N most
    recently stored articles instead of the whole corpus, for a machine the memory floor
    forbids a whole-corpus scan (every field VM at 3.8 GiB: no source was ever judged on any
    of them). Its memory is set by N. The result says so (``sample_articles``), so a verdict
    reached against it is labelled as such rather than read as a whole-corpus judgement. The
    furniture layer is SKIPPED in a sample: it runs one keyword query per source in the cut,
    which is not bounded by N, and its share is a soft criterion that can never disqualify --
    so it reads 0.0, the honest zero ``with_furniture=False`` already publishes.
    """
    from src.analytics import serve_gate

    sampled = sample_articles is not None
    # The whole history is held as flat columns, 52 bytes an article, not as a list of ArticleStat at
    # about 640 (row 1115: over 1 GB at the 1.88 M articles of the 2026-12-16 field diagnostics). Same
    # stats, same order (both walk the table in id order); only their URL is not kept, and no cohort
    # statistic reads it. The bounded sample and a ``since`` window keep the list: the window's
    # statement returns rows in created_at order, which decides per-source language ties (read B on
    # #2717), and its only caller is the on-demand paired report.
    stats: Iterable[sq.ArticleStat]
    if sample_articles is None and since is None:
        stats = sq.collect_article_columns(session, should_pause=should_pause)
    else:
        stats = sq.collect_article_stats(
            session, should_pause=should_pause, since=since,
            recent_limit=int(sample_articles) if sample_articles is not None else None,
        )
    cohort = cohort_from_stats(stats)
    per = per_source_metrics(
        session, cohort=cohort, stats=stats, should_pause=should_pause, since=since,
        article_scope={int(st.article_id) for st in stats} if sampled else None,
    )
    if sampled:
        with_furniture = False
    # RC06: when a window is in force, the furniture fingerprints below must be built from
    # the SAME articles as every other criterion. Computing them over the whole history
    # inside a windowed verdict would make one criterion answer a different question from
    # its five neighbours, and the two verdicts this feeds would stop being comparable --
    # which is the only reason to publish them side by side.
    in_window: set[int] | None = (
        {int(st.article_id) for st in stats} if since is not None else None
    )
    furn_df: dict[str, int] | None = None
    furn_n: int | None = None
    if with_furniture and per:
        shares_input = list(per)
        # ONE SOURCE AT A TIME (the 2026-12-16 field diagnostics: this cut held every article id of the corpus
        # at once, 1.9 M rows fetched as ORM rows, in an allocation burst of 36 M blocks on a 4.8 GB machine that
        # was later killed out of memory). Each source's ids are read when its turn comes, ascending by id; only one
        # source's ids are held. The order is now FIXED: the one IN(...) read it replaces had no ORDER BY, so after
        # ANALYZE SQLite could answer through idx_article_source_published and a source above the sample cap drew
        # its seeded sample from a published_at order instead (read A on #2715). Below the cap nothing can differ.
        import random

        per_top: dict[int, list[str]] = {}
        for sid in shares_input:
            # The memory guard's callback, per source, as the scoped read already does (read B on #2715): this loop
            # is ~6,600 id reads and keyword queries on a field store, and nothing could pause it before.
            if should_pause is not None and should_pause():
                raise sq.ScanPaused(f"paused before the furniture fingerprint of source {sid}")
            ids = _source_article_ids(session, sid)
            if in_window is not None:
                ids = [a for a in ids if int(a) in in_window]
            if not ids:
                per_top[sid] = []
                continue
            if len(ids) > sq.FINGERPRINT_SAMPLE_CAP:
                ids = sorted(
                    random.Random(sq.DEFAULT_SEED + sid).sample(ids, sq.FINGERPRINT_SAMPLE_CAP)
                )
            ck = sq.q.corpus_keywords(session, article_ids=ids, limit=sq.TOP_KEYWORDS)
            per_top[sid] = [term["normalized"] for term in ck.get("terms", [])]
        outlet_of = OutletMap(session).key       # the DF and its denominator count outlets, as the report does
        furn_df = sq.compute_cross_source_df(per_top, outlet_of)
        furn_n = sq.count_outlets(per_top, outlet_of)
        _flag, shares = sq.flag_furniture_sources(per_top, furn_df, n_sources=furn_n)
        for sid, m in per.items():
            m["furniture_share"] = shares.get(sid, 0.0)
    else:
        for m in per.values():
            m["furniture_share"] = 0.0

    return {
        "cohort": cohort,
        "cohort_cut": source_cohort_cut(per, min_articles=min_articles),
        "min_articles": min_articles,
        "furniture_df": furn_df,
        "furniture_n_sources": furn_n,
        "token": serve_gate.change_token(session, articles=True, sources=True),
        "articles": len(stats),
        "sources": len(per),
        # Present and NULL on a whole-history cut, so a reader can always tell which of the
        # two a cut is without inferring it from the article count.
        "window_start": since.isoformat() if since is not None else None,
        # Present and NULL on a whole-corpus cut, for the same reason: a verdict judged
        # against a bounded sample must be able to say so (qualification labels its
        # attempt rows with it).
        "sample_articles": int(sample_articles) if sample_articles is not None else None,
        "per_source": per,
    }


def scoped_metrics(
    session: Session, source_ids: set[int], frozen: dict, *,
    should_pause: Callable[[], bool] | None = None,
    per_source_recent: int | None = None,
) -> dict[int, dict]:
    """The candidates' OWN metrics, scoped in SQL, judged against ``frozen``'s cohort (S5.1).

    A source absent from the result has ZERO stored articles -- the 2026-07-23 zero-evidence
    rule -- and the caller must keep testing MEMBERSHIP rather than reading a missing entry as
    a clean pass."""
    per = per_source_metrics(
        session, source_ids=source_ids, cohort=frozen["cohort"], should_pause=should_pause,
        per_source_recent=per_source_recent,
    )
    if not per:
        return per
    df = frozen.get("furniture_df")
    if df is None:
        for m in per.values():
            m["furniture_share"] = 0.0
    else:
        shares = _furniture_share_by_source(
            session, list(per), cross_df=df, n_sources=frozen.get("furniture_n_sources"),
            per_source_recent=per_source_recent,
        )
        for sid, m in per.items():
            m["furniture_share"] = shares.get(sid, 0.0)
    return per


def _furniture_share_by_source(
    session: Session, source_ids: list[int], *,
    cross_df: dict[str, int] | None = None, n_sources: int | None = None,
    per_source_recent: int | None = None,
) -> dict[int, float]:
    """Per-source top-12 furniture share, reusing the source_quality fingerprint + cross-source DF.
    Bounded per-source sample (the FINGERPRINT_SAMPLE_CAP guard) so the IN(...) stays safe.

    ``cross_df``/``n_sources`` (S5.1) let a caller supply a FROZEN document-frequency map
    instead of deriving one from ``source_ids``. That distinction is load-bearing rather than
    an optimisation: "how much of this source's top-12 is furniture" is measured against how
    ubiquitous those terms are ACROSS SOURCES, so deriving the DF from a 20-source batch would
    give the same source a different share in every batch it appeared in. The source's own
    top-12 is its own metric; the DF is the cohort's."""
    import random

    # Row 1112: with no ``per_source_recent`` this was one IN(...) read of EVERY article id of every listed source
    # (the whole corpus from ``audit_sources``: the diagnostics audit and the bundle export), held at once and in no
    # fixed order. It is now read one source at a time, ascending by id -- the order the cohort cut uses (#2715), so
    # the report's furniture share and qualification's cannot draw different samples. The candidates' bounded read
    # (``per_source_recent``, a batch of about 20 sources, already ascending) keeps its one call.
    source_to_articles = (
        sq_source_to_articles(session, source_ids=set(source_ids), per_source_recent=per_source_recent)
        if per_source_recent is not None else None
    )
    per_top: dict[int, list[str]] = {}
    for sid in source_ids:
        if source_to_articles is not None:
            ids = source_to_articles.get(sid, [])
        else:
            ids = _source_article_ids(session, sid)
        if not ids:
            per_top[sid] = []
            continue
        if len(ids) > sq.FINGERPRINT_SAMPLE_CAP:
            ids = sorted(random.Random(sq.DEFAULT_SEED + sid).sample(ids, sq.FINGERPRINT_SAMPLE_CAP))
        ck = sq.q.corpus_keywords(session, article_ids=ids, limit=sq.TOP_KEYWORDS)
        per_top[sid] = [t["normalized"] for t in ck.get("terms", [])]
    outlet_of = OutletMap(session).key if cross_df is None or n_sources is None else None
    df = cross_df if cross_df is not None else sq.compute_cross_source_df(per_top, outlet_of)
    n = n_sources if n_sources is not None else sq.count_outlets(per_top, outlet_of)
    _flagged, shares = sq.flag_furniture_sources(per_top, df, n_sources=n)
    return shares


def _source_article_ids(session: Session, source_id: int) -> list[int]:
    """One source's article ids, ascending: an indexed read (``idx_article_source_id``) of that source only."""
    from src.database.models import Article

    return [int(a) for (a,) in session.query(Article.id).filter(Article.source_id == int(source_id)).order_by(Article.id)]


def sq_source_to_articles(
    session: Session, *, source_ids: set[int] | None = None,
    per_source_recent: int | None = None,
) -> dict[int, list[int]]:
    """``{source_id: [article_id, ...]}``. ``source_ids`` scopes it in SQL (S5.1) -- the
    unscoped form walks every article row in the corpus, which is fine once per run and is
    not fine once per batch of 20."""
    from src.database.models import Article
    q = session.query(Article.id, Article.source_id)
    if source_ids is not None:
        if not source_ids:
            return {}
        if per_source_recent is not None:
            # The candidates' bounded read: each source's newest N ids, one indexed query
            # each, so a long-lived source never materialises its whole history.
            out_r: dict[int, list[int]] = {}
            for sid_ in sorted(source_ids):
                rows = (
                    session.query(Article.id).filter(Article.source_id == sid_)
                    .order_by(Article.id.desc()).limit(int(per_source_recent))
                )
                # ASCENDING, like the unbounded read: the furniture sample below is seeded and
                # order-dependent, so a source under the cap must draw the same articles.
                out_r[int(sid_)] = sorted(int(a) for (a,) in rows)
            return out_r
        q = q.filter(Article.source_id.in_(sorted(source_ids)))
    out: dict[int, list[int]] = {}
    for aid, sid in q:
        if sid is not None:
            out.setdefault(int(sid), []).append(int(aid))
    return out


# --------------------------------------------------------------------------- #
# Cohort-relative criterion flagging + status derivation (PURE)
# --------------------------------------------------------------------------- #

def source_cohort_cut(per_source: dict[int, dict], *,
                      min_articles: int = MIN_SOURCE_ARTICLES) -> dict[str, dict[str, dict]]:
    """The per-language, per-criterion robust baselines a source is judged against, split out
    of ``flag_criteria`` so they can be frozen once per run (S5.1). PURE.

    This is a SOURCE-level cohort, so it is only meaningful over every auditable source in
    the corpus -- which is exactly why it has to be frozen rather than recomputed from
    whatever handful of candidates a batch happens to hold."""
    auditable = {sid: m for sid, m in per_source.items() if m["article_count"] >= min_articles}
    by_lang: dict[str, dict[str, list[float]]] = {}
    for m in auditable.values():
        lang = m["dominant_lang"]
        c = by_lang.setdefault(lang, {name: [] for name in _CRIT_NAMES})
        for name in _CRIT_NAMES:
            c[name].append(m[name])
    cut: dict[str, dict[str, dict]] = {}
    for lang, vals in by_lang.items():
        cut[lang] = {name: sq.robust_stats(vals[name]) for name in _CRIT_NAMES}
    return cut


def flag_criteria(per_source: dict[int, dict], *, cohort_floor: int = SOURCE_COHORT_FLOOR,
                  min_articles: int = MIN_SOURCE_ARTICLES, tail_p: int = TAIL_P,
                  cohort_cut: dict[str, dict[str, dict]] | None = None) -> dict[int, list[dict]]:
    """For each auditable source, the LIST of criteria whose value sits in the BAD tail of the
    source's SAME-LANGUAGE cohort — each with value + baseline + n + how it was ``flagged_by``. A
    cohort below ``cohort_floor`` sources gets NO baseline, so the SOFT (style-ambiguous) criteria
    are not flaggable there (said honestly, ``baseline: null``). An EXTRACTION-FAILURE criterion that
    declares an ``abs_floor`` additionally flags on it, so a broken scrape stays visible even with no
    usable cohort / a wholly-degraded cohort (the nearest-rank tail trap) — today that is
    ``pathology_rate`` alone, at ``PATHOLOGY_ABS_FLOOR``; ``link_density_rate`` declares none because
    none has been measured. Each EF criterion is gated on ITS OWN raw article count. PURE."""
    auditable = {sid: m for sid, m in per_source.items() if m["article_count"] >= min_articles}
    # The cohort baselines: derived from THESE sources unless a frozen cut is supplied
    # (S5.1). Each rs carries n; usable only when n >= cohort_floor.
    cut = cohort_cut if cohort_cut is not None else source_cohort_cut(
        per_source, min_articles=min_articles
    )

    out: dict[int, list[dict]] = {}
    for sid, m in auditable.items():
        lang = m["dominant_lang"]
        fails: list[dict] = []
        # A language the frozen cohort has never seen has NO baseline -- an empty
        # robust_stats reads n=0, so the soft criteria are not flaggable, which is the
        # same honest answer a below-floor cohort gets. Never a borrowed baseline.
        lang_cut = cut.get(lang, {})
        for crit in CRITERIA:
            name, bad = crit["name"], crit["bad"]
            rs = lang_cut.get(name) or sq.robust_stats([])
            v = m[name]
            has_baseline = rs["n"] >= cohort_floor and rs["p90"] is not None
            tail_hit = has_baseline and ((v > rs["p90"]) if bad == "high" else (v < rs["p10"]))
            # An extraction-failure verdict needs enough evidence to BE a signature. On a
            # clean cohort (p90 == 0.0) the tail test degenerates to "> 0", so a single
            # pathological article would otherwise read as a broken scrape.
            #
            # EACH EF CRITERION COUNTS ITS OWN EVIDENCE (B6, 2026-09-15). Before there was
            # exactly one, so this guard read `pathology_articles` directly; with a second,
            # that would have gated `link_density_rate` on the PATHOLOGY count — a source
            # with 400 link-dense articles and no pathology would have been silently
            # un-flagged, and a source with 6 pathological articles would have carried a
            # link-density flag it had no evidence for. A criterion's evidence is its own.
            evidence_key = crit.get("evidence_key")
            evidence = m.get(evidence_key, 0) if evidence_key else 0
            if tail_hit and crit["extraction_failure"] and evidence < _MIN_PATHOLOGY_ARTICLES:
                tail_hit = False
            # The absolute-floor escape fires only where a floor has actually been ARGUED for
            # that criterion -- pathology's 0.5 (kept, and recorded unreachable, per Q1107).
            # `link_density_rate` declares None: no catastrophe level has been measured for
            # it, and inventing one to fill the column is the fabricated-threshold defect.
            abs_floor = crit.get("abs_floor")
            abs_hit = abs_floor is not None and v >= abs_floor
            if not (tail_hit or abs_hit):
                continue
            flagged_by = (["cohort_tail"] if tail_hit else []) + (["absolute_floor"] if abs_hit else [])
            fails.append({
                "criterion": name, "value": v, "direction": bad,
                "extraction_failure": crit["extraction_failure"],
                "flagged_by": flagged_by,
                "baseline": ({"median": rs["median"], "p10": rs["p10"], "p90": rs["p90"],
                              "mad": rs["mad"], "n": rs["n"]} if has_baseline else None),
                "absolute_floor": abs_floor,
                # The raw evidence behind an extraction-failure flag, so a reader can see
                # whether a rate rests on 6 articles or 600 without recomputing it. Named,
                # because with two EF criteria "the count" is ambiguous.
                **({"evidence_key": evidence_key, "evidence_articles": evidence,
                    "min_articles_for_tail": _MIN_PATHOLOGY_ARTICLES}
                   if crit["extraction_failure"] else {}),
                # Kept under its old name for the one criterion that had it, so a reader or
                # a stored report from before B6 is not silently reinterpreted.
                **({"pathology_articles": m.get("pathology_articles")}
                   if name == "pathology_rate" else {}),
            })
        out[sid] = fails
    return out


def derive_status(failing: list[dict]) -> str:
    """Categorical status from the LIST of failing criteria — NOT a blended score, and built to
    HONOUR THE REFRAME: soft, style-ambiguous signals (short articles, atypical keyword stats,
    furniture overlap) NEVER exceed ``watch`` on their own — terse or unfamiliar prose is legitimate
    variety, so it can never be marked degraded/failing for it. Only the ``extraction_failure``
    signature (pathology_rate = the furniture-repetition / nav-DOM 'Share Now ×30' pattern) can:
    ``failing`` = that signature CORROBORATED by >=1 other tail signal (signature + sustained
    low-yield = a systematically non-usable source); ``degraded`` = the signature ALONE (a lone
    extraction-failure signal worth review, never yet auto-acted); ``watch`` = soft-only signal(s);
    ``healthy`` = none.

    R844 (row 449): a ``corroborates_only`` criterion (``link_density_rate``) is never the
    signature itself. It counts toward ``failing`` beside a primary signature, and without one
    it is a soft signal like the others: ``watch`` at most, so it can never disqualify alone.
    Read by criterion NAME, so a stored list from before R844 is judged by today's rule."""
    ef = [f for f in failing if f["extraction_failure"] and f.get("criterion") not in _CORROBORATING_ONLY_CRIT]
    if ef and len(failing) >= 2:
        return "failing"
    if ef:
        return "degraded"
    if failing:
        return "watch"
    return "healthy"


def should_auto_demote(audit: SourceAudit, *, enabled: bool = False) -> tuple[bool, str | None]:
    """Whether to auto-demote (``enabled=false`` + reason). DEFAULT-OFF (ruling Q2a): with
    ``enabled=False`` this ALWAYS returns ``(False, None)``. When enabled, it fires ONLY on the
    high-confidence extraction-failure signature (status ``failing``, i.e. >=2 extraction-failure
    criteria), NEVER on structural style, NEVER on a soft/watch flag, and NEVER on an allowlisted
    source. Reversible by construction (the caller sets enabled=false + records the reason)."""
    if not enabled or audit.allowlisted or audit.status != "failing":
        return (False, None)
    sig = ", ".join(f"{f['criterion']}={f['value']}" for f in audit.failing_criteria
                    if f["extraction_failure"])
    corrob = ", ".join(f"{f['criterion']}={f['value']}" for f in audit.failing_criteria
                       if not f["extraction_failure"])
    return (True, f"auto-demote: extraction-failure signature ({sig})"
                  + (f" corroborated by {corrob}" if corrob else ""))


def region_self_audit(audits: list[SourceAudit]) -> dict:
    """Per-region flag distribution — the diversity guardrail. Surfaces whether failing/degraded
    flags concentrate in an under-represented region (which would erode the de-US-centring
    investment). Counts only; the operator reads it before enabling any auto-action."""
    # NB: STATUS NAMES ARE NEVER DICT KEYS in the returned payload — "degraded" contains the
    # substring "grade", which the project's recursive no-score key-walkers ban (source_quality /
    # conjunction / scale_bench tests). Per-status tallies ride as {"status": s, "n": n} objects
    # (status as a VALUE, safe) so the audit stays honestly free of score-like keys.
    counts: dict[str, dict[str, int]] = {}
    for a in audits:
        r = a.region or "unknown"
        d = counts.setdefault(r, dict.fromkeys(STATUSES, 0))
        d[a.status] += 1
    out = {}
    for r, d in sorted(counts.items()):
        total = sum(d.values())
        out[r] = {"counts": [{"status": s, "n": d[s]} for s in STATUSES], "total": total,
                  "pct_failing": round(100.0 * d["failing"] / total, 2) if total else 0.0}
    return {
        "by_region": out,
        "caveat": "A high pct_failing concentrated in an under-represented region is a RED FLAG — "
                  "review before enabling auto-demote; never disproportionately cut a bucket. Counts "
                  "only, no score.",
    }


def audit_sources(
    session: Session, *, allowlist: set[str] | None = None, with_furniture: bool = True,
    min_articles: int = MIN_SOURCE_ARTICLES, cohort_floor: int = SOURCE_COHORT_FLOOR,
) -> dict:
    """The full audit: per-source status + failing-criteria list + the region self-audit. Read-only,
    count-only (furniture adds a bounded per-source keyword query when ``with_furniture``). FLAG-ONLY
    — the returned rows carry auto_demote_candidate (computed with enabled=False by default, so it is
    always False here; the caller decides whether to enable). No blended score."""
    allowlist = allowlist or set()
    per = per_source_metrics(session)
    if with_furniture:
        shares = _furniture_share_by_source(session, list(per))
        for sid, m in per.items():
            m["furniture_share"] = shares.get(sid, 0.0)
    else:
        for m in per.values():
            m["furniture_share"] = 0.0

    fails_by_source = flag_criteria(per, cohort_floor=cohort_floor, min_articles=min_articles)
    audits: list[SourceAudit] = []
    for sid, m in per.items():
        if m["article_count"] < min_articles:
            continue
        fails = fails_by_source.get(sid, [])
        allowlisted = (m["domain"] or "") in allowlist
        status = derive_status(fails)
        if allowlisted and status == "failing":
            status = "watch"  # an allowlisted source is never marked failing (guardrail)
        audits.append(SourceAudit(
            source_id=sid, domain=m["domain"], language=m["language"], region=m["region"],
            article_count=m["article_count"],
            metrics={name: m[name] for name in _CRIT_NAMES},
            failing_criteria=fails, status=status, allowlisted=allowlisted,
        ))

    # worst status first, and within a status the LARGEST-corpus source first (most junk = most
    # worth an operator's attention): sort ascending by (status-rank, article_count) then reverse.
    audits.sort(key=lambda a: (STATUSES.index(a.status), a.article_count), reverse=True)
    # per-status tallies as {"status": s, "n": n} objects — NEVER status-as-key ("degraded" would
    # trip the no-score key-walkers; see region_self_audit).
    _counts = dict.fromkeys(STATUSES, 0)
    for a in audits:
        _counts[a.status] += 1
    return {
        "schema": SCHEMA,
        "sources_audited": len(audits),
        "min_articles": min_articles,
        "status_counts": [{"status": s, "n": _counts[s]} for s in STATUSES],
        "criteria": list(CRITERIA),
        "region_self_audit": region_self_audit(audits),
        "sources": [
            {
                "source_id": a.source_id, "domain": a.domain, "language": a.language,
                "region": a.region, "article_count": a.article_count, "status": a.status,
                "allowlisted": a.allowlisted, "metrics": a.metrics,
                "failing_criteria": a.failing_criteria,
                "auto_demote_candidate": should_auto_demote(a, enabled=False)[0],
            }
            for a in audits
        ],
        "method": "Per-source extraction-validity criteria, each corpus-relative to the source's "
                  "same-language cohort (robust median+MAD+percentiles, n shown); status is the "
                  "categorical rollup of the failing-criteria list, never a blended score.",
        "caveat": "Audits EXTRACTION VALIDITY, never editorial merit — terse/unfamiliar prose is "
                  "legitimate variety and is never flagged for it. Flag-only; auto-demote is "
                  "default-off (ruling Q2a) and reversible. A cohort below the floor gets no "
                  "baseline (honest). No composite score.",
    }


def run_source_audit_selftest() -> dict:
    """Prove the PURE mechanism (flag_criteria / derive_status / should_auto_demote / region
    self-audit) on hand-built per-source metrics — no DB, no score. The load-bearing checks: the
    EXTRACTION-FAILURE source is flagged failing; an ATYPICAL-but-valid source (terse prose = short
    articles only, no extraction-failure signature) is NOT failing; auto-demote is default-off; an
    allowlisted source is capped; a small cohort gets no baseline."""
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "passed": bool(ok), "detail": detail})

    def m(sid, *, lang="en", region="gb", n=100, outlier=0.1, path=0.02, mism=0.0, short=0.1,
          furn=0.1, path_articles=None, link=0.0, link_articles=None):
        return {"domain": f"s{sid}.example", "language": lang, "region": region, "article_count": n,
                "dominant_lang": lang, "outlier_rate": outlier, "pathology_rate": path,
                # Derived from the rate so the fixture stays self-consistent: the real
                # per_source_metrics carries both, and the tail guard reads the COUNT.
                "pathology_articles": round(path * n) if path_articles is None else path_articles,
                # B6's second extraction-failure criterion, with its OWN count -- the fixture
                # keeps them independent on purpose, because the defect this guards against is
                # one criterion being gated on the other's evidence.
                "link_density_rate": link,
                "link_dense_articles": round(link * n) if link_articles is None else link_articles,
                "language_mismatch_rate": mism, "short_article_rate": short, "furniture_share": furn}

    # a healthy cohort (>= floor sources) + one clear EXTRACTION-FAILURE (high pathology + high short)
    per = {i: m(i) for i in range(10)}
    per[99] = m(99, path=0.9, short=0.8, outlier=0.9, furn=0.6)   # deswater-like nav source
    per[50] = m(50, short=0.85)                                    # terse-prose source: ONLY short high
    fails = flag_criteria(per, cohort_floor=8, min_articles=20)
    audits = {sid: SourceAudit(source_id=sid, domain=per[sid]["domain"], language="en", region="gb",
                               article_count=100, metrics={}, failing_criteria=fails.get(sid, []),
                               status=derive_status(fails.get(sid, []))) for sid in per}
    check("extraction_failure_source_is_failing", audits[99].status == "failing", str(audits[99].failing_criteria))
    check("terse_prose_source_not_failing", audits[50].status != "failing",
          f"{audits[50].status}: {[f['criterion'] for f in audits[50].failing_criteria]}")
    check("healthy_source_is_healthy", audits[0].status == "healthy")

    # auto-demote default-off
    check("auto_demote_off_by_default", should_auto_demote(audits[99], enabled=False) == (False, None))
    demote, reason = should_auto_demote(audits[99], enabled=True)
    check("auto_demote_fires_only_when_enabled_on_failing", demote is True and reason is not None)
    check("auto_demote_never_on_terse_prose", should_auto_demote(audits[50], enabled=True)[0] is False)
    allow = SourceAudit(source_id=99, domain="s99.example", language="en", region="gb",
                        article_count=100, failing_criteria=audits[99].failing_criteria,
                        status="watch", allowlisted=True)  # capped at watch by the guardrail
    check("allowlisted_never_auto_demoted", should_auto_demote(allow, enabled=True)[0] is False)

    # small cohort -> no baseline -> the SOFT (style-ambiguous) criteria are not flaggable (honest
    # gap); but the ABSOLUTE extraction-failure floor still catches a broken source there.
    small = {i: m(i) for i in range(3)}
    small[8] = m(8, short=0.9, outlier=0.9, furn=0.9, path=0.0)   # soft-only -> no cohort -> no flags
    small[9] = m(9, path=0.9)                                     # absolute pathology -> still caught
    small_fails = flag_criteria(small, cohort_floor=8, min_articles=20)
    check("small_cohort_no_baseline", small_fails.get(8) == [], str(small_fails.get(8)))
    check("small_cohort_pathology_caught_by_absolute_floor",
          [f["criterion"] for f in small_fails.get(9, [])] == ["pathology_rate"])

    # B6 (2026-09-15): THE SECOND EXTRACTION-FAILURE CRITERION, and the separation that makes
    # it safe. Two sources, each carrying ONE of the two signatures and none of the other:
    # before the per-criterion evidence key, the link-dense source would have been gated on a
    # pathology count it does not have (silently un-flagged) and the pathological source would
    # have carried a link-density flag it has no evidence for.
    b6 = {i: m(i) for i in range(10)}
    b6[70] = m(70, link=0.9, link_articles=90, path=0.0, path_articles=0)   # link farm only
    b6[71] = m(71, path=0.9, path_articles=90, link=0.0, link_articles=0)   # furniture only
    b6f = flag_criteria(b6, cohort_floor=8, min_articles=20)
    check("link_density_is_flagged_on_its_own_evidence",
          any(f["criterion"] == "link_density_rate" for f in b6f.get(70, []))
          and not any(f["criterion"] == "pathology_rate" for f in b6f.get(70, [])),
          str([f["criterion"] for f in b6f.get(70, [])]))
    check("pathology_is_not_credited_with_link_density",
          any(f["criterion"] == "pathology_rate" for f in b6f.get(71, []))
          and not any(f["criterion"] == "link_density_rate" for f in b6f.get(71, [])),
          str([f["criterion"] for f in b6f.get(71, [])]))
    # ...and the criterion with NO absolute floor never reports one, however high the value.
    check("link_density_declares_no_absolute_floor",
          all(f.get("absolute_floor") is None
              for f in b6f.get(70, []) if f["criterion"] == "link_density_rate"),
          str(b6f.get(70, [])))
    # Q1107 = a: 0.5 is KEPT and recorded UNREACHABLE. The selftest carries the record so the
    # claim travels with the artifact rather than living only in a comment.
    check("pathology_absolute_floor_recorded_unreachable",
          PATHOLOGY_ABS_FLOOR_STATUS["value"] == 0.5
          and PATHOLOGY_ABS_FLOOR_STATUS["reachable_in_the_field"] is False
          and bool(PATHOLOGY_ABS_FLOOR_STATUS["measured"].strip()),
          str(PATHOLOGY_ABS_FLOOR_STATUS))

    # H1 regression: a DEGRADED cohort where extraction-failure sources are a large fraction — the
    # robust p90 lands on a bad value so the cohort tail can't see them, but the absolute floor keeps
    # the worst visible (it must never read healthy precisely when a whole cohort is breaking).
    degraded_cohort = {i: m(i) for i in range(6)}
    degraded_cohort[97] = m(97, path=0.95, short=0.9, outlier=0.9)
    degraded_cohort[98] = m(98, path=0.95, short=0.9, outlier=0.9)
    dc = flag_criteria(degraded_cohort, cohort_floor=8, min_articles=20)
    dc_status = derive_status(dc.get(97, []))
    check("degraded_cohort_worst_not_healthy",
          any(f["criterion"] == "pathology_rate" for f in dc.get(97, [])) and dc_status != "healthy",
          f"{dc_status}: {[f['criterion'] for f in dc.get(97, [])]}")

    # The CLEAN-cohort direction (field bundle 2026-08-02). A healthy cohort's pathology
    # p90 is exactly 0.0, so `> p90` degenerates to `> 0` and ONE bad article out of
    # thousands read as an extraction failure. All 63 sources the field report called
    # "failing" were this, every one below its own absolute floor.
    clean = {i: m(i, path=0.0, path_articles=0) for i in range(10)}
    clean[42] = m(42, n=1992, path=0.0005, path_articles=1)  # nicematin.com, verbatim
    cf = flag_criteria(clean, cohort_floor=8, min_articles=20)
    check("one_bad_article_in_thousands_is_not_an_extraction_failure",
          derive_status(cf.get(42, [])) != "failing"
          and not any(f["criterion"] == "pathology_rate" for f in cf.get(42, [])),
          f"{derive_status(cf.get(42, []))}: {[f['criterion'] for f in cf.get(42, [])]}")

    # ...and the NEGATIVE-SPACE TWIN: the guard must not blind the tail test. A source with
    # REAL evidence, still well under the absolute floor, must remain visible on the cohort
    # tail alone -- otherwise this fix would have traded false alarms for a real miss.
    clean[43] = m(43, n=400, path=0.05, path_articles=20)
    cf2 = flag_criteria(clean, cohort_floor=8, min_articles=20)
    check("a_real_pathology_signature_below_the_absolute_floor_is_still_flagged",
          any(f["criterion"] == "pathology_rate" for f in cf2.get(43, [])),
          f"{[f['criterion'] for f in cf2.get(43, [])]}")

    # region self-audit + no score
    ra = region_self_audit([SourceAudit(1, "a", "en", "gb", 100, status="failing"),
                            SourceAudit(2, "b", "fr", "fr", 100, status="healthy")])
    gb_failing = next(c["n"] for c in ra["by_region"]["gb"]["counts"] if c["status"] == "failing")
    check("region_self_audit_counts", gb_failing == 1)
    no_score = True
    try:
        walk_no_score({"criteria": list(CRITERIA)})
        walk_no_score(ra)
    except AssertionError:
        no_score = False
    check("no_score_field", no_score)

    passed = all(c["passed"] for c in checks)
    return {
        "schema": "oo-source-audit-selftest-1",
        "passed": passed, "checks": checks, "total": len(checks),
        "passed_count": sum(1 for c in checks if c["passed"]),
        "failed_count": sum(1 for c in checks if not c["passed"]),
        "method": "Hand-built per-source metrics through flag_criteria/derive_status/"
                  "should_auto_demote/region_self_audit.",
        "caveat": "Verifies the pure mechanism + the load-bearing reframe (terse prose is not "
                  "failing); the DB aggregation is covered by the pytest corpus. No score.",
    }


# --------------------------------------------------------------------------- #
# RC06 (2026-09-15): the RECENCY-WINDOWED verdict, published BESIDE the whole-history one
# --------------------------------------------------------------------------- #

#: The window, in days. RC06's blank answer takes the register's stated default (a): a
#: 90-day window published BESIDE the whole-history verdict, never replacing it. The sheet's
#: Q1108 = a says six months over the whole history instead; BOTH ANSWERS STAND and the
#: CONFLICT is recorded rather than resolved here, so this constant is a labelled ASSUMPTION
#: and changing it is a one-line edit if the maintainer writes the other letter.
RECENCY_WINDOW_DAYS = 90


def recency_window_start(now: datetime | None = None, *, days: int = RECENCY_WINDOW_DAYS):
    """The instant the window opens. Naive UTC, matching what ``Article.created_at`` holds."""
    ref = now or datetime.now(UTC)
    start = ref - timedelta(days=max(1, int(days)))
    return start.replace(tzinfo=None) if start.tzinfo is not None else start


def paired_verdicts(
    session: Session, *, now: datetime | None = None, days: int = RECENCY_WINDOW_DAYS,
    source_ids: set[int] | None = None,
    min_articles: int = MIN_SOURCE_ARTICLES,
) -> dict:
    """Both verdicts for every auditable source: the whole history AND the recent window,
    each with its own n, side by side and never merged.

    WHY BESIDE AND NOT INSTEAD (RC06). A source that was broken for two years and fixed last
    month, and a source that worked for two years and broke last month, have the SAME
    whole-history rate and opposite futures; a window alone loses the first source's history
    and the whole history alone loses the second's news. Publishing one number would have to
    choose which of those two failures to ship. Publishing both, each labelled with its own
    n, chooses neither -- and the DISAGREEMENT between them is the actual signal, which is
    why ``changed`` is computed and named rather than left to a reader's subtraction.

    EACH WINDOW IS JUDGED AGAINST ITS OWN COHORT. A windowed source measured against a
    whole-history baseline would be compared with a population it is not part of -- the
    fabricated-baseline defect this module already refuses when a caller scopes a scan
    without freezing a cohort. So the window gets its own cohort, computed over the window.

    A source with too few articles IN THE WINDOW is reported as such rather than judged:
    `windowed: null` with the count that was available, which is the 2026-07-23 zero-evidence
    rule applied to a smaller population. Read-only; no verdict is written anywhere.
    """
    if source_ids is not None:
        # Refused rather than ignored: each verdict is judged against a cohort computed over
        # its own whole population, and a scoped scan would judge a handful of sources
        # against a baseline made of themselves -- the fabricated-baseline defect this
        # module refuses everywhere else.
        raise ValueError(
            "paired_verdicts judges against whole-population cohorts and cannot be scoped; "
            "filter the returned `sources` list instead"
        )
    ref = now or datetime.now(UTC)
    since = recency_window_start(ref, days=days)

    # BOTH sides go through `frozen_cohort`, not `per_source_metrics` alone: that is where
    # `furniture_share` is computed, and a windowed verdict missing a criterion the
    # whole-history one has would be a different KIND of verdict wearing the same name.
    whole_cut = frozen_cohort(session, min_articles=min_articles)
    whole = whole_cut["per_source"]
    whole_fails = flag_criteria(
        whole, min_articles=min_articles, cohort_cut=whole_cut["cohort_cut"]
    )

    window_cut = frozen_cohort(session, min_articles=min_articles, since=since)
    windowed = window_cut["per_source"]
    window_fails = flag_criteria(
        windowed, min_articles=min_articles, cohort_cut=window_cut["cohort_cut"]
    )

    rows: list[dict] = []
    for sid, m in sorted(whole.items()):
        w = windowed.get(sid)
        whole_status = derive_status(whole_fails.get(sid, []))
        w_articles = int(w["article_count"]) if w else 0
        judgeable = w is not None and w_articles >= min_articles
        w_status = derive_status(window_fails.get(sid, [])) if judgeable else None
        rows.append({
            "source_id": sid,
            "domain": m.get("domain"),
            "whole_history": {
                "status": whole_status,
                "n": int(m["article_count"]),
                "criteria": [f["criterion"] for f in whole_fails.get(sid, [])],
            },
            "window": {
                "status": w_status,
                "n": w_articles,
                "criteria": (
                    [f["criterion"] for f in window_fails.get(sid, [])] if judgeable else []
                ),
                # Said rather than implied: a null verdict because the window is too thin is
                # a different fact from a null verdict because the source is fine.
                "not_judged_reason": (
                    None if judgeable else
                    f"only {w_articles} article(s) ingested in the window; "
                    f"{min_articles} are needed to judge"
                ),
            },
            # The disagreement, which is the whole point of publishing two.
            "changed": bool(w_status is not None and w_status != whole_status),
        })

    judged = [r for r in rows if r["window"]["status"] is not None]
    return {
        "window_days": int(days),
        "window_start": since.isoformat(),
        "as_of": ref.isoformat(),
        "sources": rows,
        "counts": {
            "audited": len(rows),
            "window_judgeable": len(judged),
            "window_too_thin": len(rows) - len(judged),
            "disagreeing": sum(1 for r in rows if r["changed"]),
        },
        "method": (
            "Two independent verdicts per source: one over the whole stored history, one "
            "over articles ingested in the last "
            f"{int(days)} days, each judged against a cohort computed over ITS OWN "
            "population. The window reads Article.created_at -- when this install fetched "
            "and parsed the page -- because the question is whether the extraction still "
            "works here, not when the publisher dated the article."
        ),
        "caveat": (
            "Neither verdict replaces the other and neither is a score. A source broken for "
            "years and fixed last month, and one that worked for years and broke last month, "
            "have the same whole-history rate and opposite futures -- so both are shown with "
            "their own n, and where they disagree that disagreement is the finding. A window "
            "holding too few articles is reported as unjudged rather than judged on thin "
            "evidence."
        ),
        "assumption": (
            "The 90-day window is a LABELLED ASSUMPTION (RC06, blank answer taking the "
            "register's stated default), published beside the whole-history verdict rather "
            "than replacing it. The answer sheet's Q1108 proposes six months over the whole "
            "history instead; both answers stand and the conflict is recorded, not resolved."
        ),
    }
