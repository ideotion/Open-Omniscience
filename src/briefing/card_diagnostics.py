"""Home-card (Lead) click diagnostics (maintainer field report 2026-06-22).

Records, for every Home card the briefing currently produces, EXACTLY what clicking it
loads in the analysis window — so we can see which cards hard-link to their own corpus
and which fall back to a fuzzy text search that loses it.

The bug it surfaces: a card WITHOUT ``article_ids`` falls back (in app.js) to
``openAnalysisFor(cardAnalyzeQuery(card))`` — a TEXT SEARCH of the card's seed term.
For e.g. the source-laundering card that means clicking searches the origin domain
("enable-javascript.com") and loads tens of thousands of articles, NOT the exact 314
citing articles the card identified. A card that carries ``article_ids`` instead opens
``openAnalysisForIds`` over precisely its set ("hard-linked").

This is a RECURRING tool (a Settings → Diagnostics button + GET endpoint): run it, send
the JSON, and the per-card verdict pinpoints every card that needs its exact corpus wired.
Read-only, no network, NO score.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from src.monitoring.secret_scrub import record_text

# Replicates app.js cardAnalyzeQuery: a quoted term in the title wins, else the card
# `key`, else the title with quotes stripped. This is the seed a search-fallback uses.
_QUOTED = re.compile(r'[“"]([^”"]{2,})[”"]')


#: Card types whose button opens something other than an article set (field test 2026-11-14 row 64: the source-candidates
#: card counts CANDIDATES, and the text search of its key loaded 0 articles behind a card saying ~300).
#: The law cards count changes of laws: their button opens the list of those changes, where a text search of the key found nothing.
_OPENS_ELSEWHERE: dict[str, str] = {
    "recipe_source_candidates": "Settings → Advanced → Sources (the candidates)",
    "law_change": "Governments → Law (the changes)",
    "law_new_text": "Governments → Law (the changes)",
}


def card_seed_query(card: dict) -> str:
    title = card.get("title") or ""
    m = _QUOTED.search(title)
    if m and m.group(1).strip():
        return m.group(1).strip()
    key = card.get("key")
    if key and str(key).strip():
        return str(key).strip()
    return re.sub(r"[“”\"]", "", title).strip()


def card_click_diagnostics(session) -> dict:
    """For each current Home card: does clicking it open its EXACT corpus (article_ids,
    "hard-linked") or a text search of its seed term ("search-fallback")? A search whose
    live FTS count differs wildly from the card's own ``n`` means the click LOSES the
    card's corpus — the dysfunction to fix, per card type."""
    # S2.3: READ the cache; never recompute. ``get_briefing(force=True)`` runs
    # refresh_briefing, which WRITES briefing_cache.json -- so a diagnostic that
    # merely reports on Home's cards was replacing the live Home feed with its own
    # result, and under a member deadline with a TRUNCATED one.
    #
    # The cache is also the RIGHT source, not merely the safe one: the question is
    # "for each card CURRENTLY on Home", and the cache is exactly what Home shows.
    # It keeps the dismissed cards the old ``include_dismissed=True`` asked for
    # (dismissal is applied at presentation, not at write), and it costs no producer
    # run at all -- so this member can no longer overrun a deadline either.
    #
    # ``get_briefing(force=False)`` is NOT a substitute: it recomputes on an absent
    # or stale cache, and a recompute writes.
    from src.briefing import service
    from src.briefing.typed_text import QUERY_LEFT_OUT, without_typed_text
    from src.database.fts import SearchQueryError, search_total

    cached = service._read_cache() or {}  # noqa: SLF001 - read, never recompute
    cards = cached.get("cards", [])
    out: list[dict] = []
    hard = soft = mismatched = 0
    by_type: dict[str, dict] = {}

    for c in cards:
        ctype = c.get("type") or "?"
        ids = c.get("article_ids") or []
        has_ids = bool(ids)
        shown = without_typed_text(c)  # row 1234: a watch's name and query are the person's words, and this report is made to be sent
        n = c.get("n")
        rec: dict = {
            "type": ctype,
            "title": shown.get("title"),
            "bucket": c.get("bucket"),
            "id": c.get("id"),
            "n": n,                                  # the corpus size the card CLAIMS
            "signal": shown.get("signal"),               # what the card is about (metric/value)
            "has_article_ids": has_ids,
            "article_ids_n": len(ids),
        }
        if ctype in _OPENS_ELSEWHERE:
            # Not an article set at all: the card counts something else and its button opens that (app-home.js).
            rec["click"] = {"mode": "view", "opens": _OPENS_ELSEWHERE[ctype]}
            rec["hard_linked"] = False
            rec["mismatch"] = False
            rec["verdict"] = f"not an article set → opens {_OPENS_ELSEWHERE[ctype]}"
        elif has_ids:
            rec["click"] = {"mode": "exact", "opens": "openAnalysisForIds", "loads_n": len(ids)}
            rec["hard_linked"] = True
            rec["mismatch"] = False
            rec["verdict"] = f"hard-linked → opens exactly {len(ids)} articles"
            hard += 1
        else:
            seed = card_seed_query(c)
            search_n: int | None = None
            err: str | None = None
            try:
                # Must match what clicking the card actually loads: the producers'
                # own article selection excludes quarantined rows, so counting them
                # here would report a MISMATCH the user never sees.
                # `search_total` returns None when the seed has no positive content to
                # search (punctuation-only / purely negative) -- distinct from 0
                # "matched nothing", but both mean the click reproduces NO corpus, which
                # is exactly the MISMATCH this diagnostic exists to report. `or 0`
                # keeps that a reported 0 instead of a TypeError that would abort the run.
                # Row 1144 (R1077 (1)): every match, counted in SQL (``search_total``, R864 (2)), never the ranked list's
                # 20k cap; the click's analysis shows the same exact total once its count arrives.
                search_n = (search_total(session, seed, exclude_quarantined=True) or 0) if seed else 0
            except SearchQueryError as exc:
                err = record_text(exc)
            if shown is not c:  # searched with the real words above, reported without them
                seed, err = QUERY_LEFT_OUT, (err and "SearchQueryError")
            # MISMATCH = the fuzzy search loads a wildly different count than the card's n
            # (or zero), i.e. clicking does NOT reproduce the card's corpus.
            mm = bool(
                n is not None
                and search_n is not None
                and (search_n == 0 or search_n > max(50, n * 3))
            )
            rec["seed_query"] = seed
            rec["click"] = {"mode": "search", "opens": "openAnalysisFor", "seed": seed,
                            "loads_n": search_n, "error": err}
            rec["hard_linked"] = False
            rec["mismatch"] = mm
            if mm:
                rec["verdict"] = (
                    f"SEARCH-FALLBACK MISMATCH → clicking runs a text search for {seed!r} and "
                    f"loads {search_n} articles, but this card is about {n} — the exact corpus is LOST"
                )
                mismatched += 1
            else:
                rec["verdict"] = f"search-fallback → text search {seed!r} loads {search_n} (card n={n})"
            soft += 1

        bt = by_type.setdefault(ctype, {"total": 0, "hard_linked": 0, "search_fallback": 0, "mismatched": 0, "view": 0})
        bt["total"] += 1
        bt["view" if ctype in _OPENS_ELSEWHERE else ("hard_linked" if has_ids else "search_fallback")] += 1
        if rec["mismatch"]:
            bt["mismatched"] += 1
        out.append(rec)

    return {
        "schema": "oo-cardclick-1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        # Say WHAT was read: "0 cards" from an absent cache and "0 cards" from a
        # Home that genuinely has none are opposite facts, and the summary alone
        # cannot tell them apart.
        "basis": (
            "the live Home cache as generated at "
            + str(cached.get("generated_at"))
            if cached
            else "no Home cache exists yet — nothing has been generated to report on"
        ),
        "cache_present": bool(cached),
        "summary": {
            "total": len(cards),
            "hard_linked": hard,
            "search_fallback": soft,
            "mismatched": mismatched,
            "view": sum(1 for r in out if r["click"]["mode"] == "view"),
        },
        "by_type": by_type,
        "cards": out,
        "method": (
            "For each Home card (Lead): what clicking its body loads in the analysis window. "
            "hard-linked = the card carries article_ids → openAnalysisForIds over its EXACT set. "
            "search-fallback = no article_ids → openAnalysisFor(seed) runs a TEXT SEARCH of the "
            "card's seed term. A search-fallback whose live FTS count differs wildly from the "
            "card's own n means the click LOSES the card's corpus (the 'no hard linking' bug). "
            "view = the card counts something that is not an article set (source candidates) and its button "
            "opens that view, so it is neither hard-linked nor a search; total = hard_linked + search_fallback + view."
        ),
        "caveat": (
            "search-fallback counts are the live FTS match for the seed term; a large mismatch "
            "vs the card's n is the dysfunction. The fix is per producer: carry article_ids."
        ),
    }
