"""
The omnibar endpoint — instant, index-backed, federated search (T13 slice 1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

One query fans out over the corpus's INDEXED surfaces and returns the first
few hits per group for the command palette: articles (FTS5, relevance-
ordered), keywords (prefix on the indexed normalized term), sources, watched
Wikipedia pages and law documents (small catalog tables). Never scan-on-type:
every group is served by an index or a small bounded table, the method is
stated in the response, and per-group totals are disclosed so the display
bound never silently hides how much matched.

Mid-typing honesty: a half-typed Boolean query ("drought AND") is not an
error condition — it falls back to a quoted-phrase match instead of a 400.
"""

from __future__ import annotations

import logging
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from src.database.fts import (
    MAX_CANDIDATES,
    ExclusionShapeError,
    QueryTooComplexError,
    SearchQueryError,
    search_ids,
    search_total,
)
from src.database.models import Article, Keyword, LawDocument, Source, WikiPage
from src.database.session import get_db
from src.database.stand_in import not_a_stand_in_source
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

router = APIRouter(prefix="/api/search", tags=["search"])

_PER_GROUP = 3  # the ruled "first THREE results"; totals are always disclosed


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_hits(db: Session, q: str, expand: object | None = None) -> tuple[list[int], str, bool]:
    """Run the corpus FTS search ONCE for every group that needs it.

    Returns ``(ids, effective_query, searchable)``. Both the articles group and the
    wiki group need the same ``search_ids(q, exclude_quarantined=True)`` result, and
    each used to run it independently -- this module's own docstring admitted the
    cost ("runs 2x full FTS ``search_ids``"). On a term matching most of the corpus
    that ranked fetch is the omnibar's dominant cost, so doing it once per keystroke
    instead of twice halves the dominant term.

    Quarantined articles (the app's own "this is a list, not an article" verdict) are
    excluded IN SQL, so a count over this set describes exactly the rows a user
    reaches by opening the full search -- /api/articles applies the same always-on
    condition. Filtering after the fact would leave the count describing a different
    set than the items.

    A half-typed Boolean mid-keystroke falls back to a quoted phrase, never a 400;
    ``searchable`` is False only when even the phrase retry fails.

    ``search_ids`` returns ``None`` -- distinct from ``[]`` -- when the query has no
    searchable positive content (punctuation-only, or purely negative). That is the
    UNSEARCHABLE case, not a zero-match case, so it is reported as such: publishing
    ``total: 0`` for a query that placed no constraint at all would be a fabricated
    zero. It also removes a latent crash. The previous code took ``len(ids)`` of that
    ``None``, which raised inside the per-group guard -- and since both FTS-backed
    groups did it, a query like ``--`` came back carrying only keywords, sources and
    law: the omnibar answered as though articles and Wikipedia had never been
    searched, with nothing in the payload saying so. Verified by driving the pre-fix
    shape rather than reasoning about it.
    """
    try:
        ids = search_ids(db, q, exclude_quarantined=True, expand=expand)  # type: ignore[arg-type]
        return ([], q, False) if ids is None else (ids, q, True)
    except (ExclusionShapeError, QueryTooComplexError):
        # Row 1121: not half-typed but an exclusion no search can run ("-a OR -b"); the phrase retry would find the
        # very words excluded, so it is unsearchable, as "-a -b" is. Row 1198: brackets nested too deep are not
        # half-typed either; the omnibar never blanks, so it says "not searchable as typed" rather than refusing.
        return [], q, False
    except SearchQueryError:
        phrase = '"' + q.replace('"', " ") + '"'
        try:
            ids = search_ids(db, phrase, exclude_quarantined=True, expand=expand)  # type: ignore[arg-type]
            return ([], phrase, False) if ids is None else (ids, phrase, True)
        except SearchQueryError:
            return [], q, False


def _articles_group(
    db: Session, q: str, hits: tuple[list[int], str, bool] | None = None,
    expand: object | None = None,
) -> dict:
    # ``hits`` is the shared per-request FTS result (see _fts_hits). It stays OPTIONAL
    # so the group is still correct standalone -- the sharing is a cost optimisation
    # in the dispatcher, not a new precondition a caller has to satisfy.
    ids, effective_q, searchable = hits if hits is not None else _fts_hits(db, q, expand)
    if not searchable:
        return {"kind": "articles", "items": [], "total": 0,
                "note": "query not searchable as typed"}
    note = (
        "FTS5 Boolean match, relevance-ordered"
        if effective_q == q
        else "FTS5 phrase match (the raw query was not a valid Boolean expression)"
    )
    # The TOTAL must be a count, never the candidate cap wearing a count's name (the
    # 2026-07-18 "never capped figures" ruling). Under the cap `len(ids)` IS exact and
    # costs nothing extra -- the common case is unchanged. Only a query that actually
    # FILLED the cap pays for one extra count(*), and that is precisely the query whose
    # `len(ids)` would otherwise have been a flat MAX_CANDIDATES on any large corpus.
    if len(ids) >= MAX_CANDIDATES:
        # The SAME hook the ids came from: a count over the un-widened query would
        # describe a different set than the rows -- the property search_total exists to
        # keep. An expanded total is still a real total (search_total takes no cap).
        exact = search_total(db, effective_q, exclude_quarantined=True, expand=expand)  # type: ignore[arg-type]
        total = len(ids) if exact is None else exact
    else:
        total = len(ids)
    rows = []
    if ids:
        top = ids[:_PER_GROUP]
        got = (
            db.query(Article.id, Article.title, Article.published_at)
            .filter(Article.id.in_(top))
            .all()
        )
        by_id = {r[0]: r for r in got}
        rows = [
            {
                "article_id": aid,
                "title": by_id[aid][1],
                "published_at": pub.isoformat() if (pub := by_id[aid][2]) else None,
                "url": f"/api/articles/{aid}/view",  # the LOCAL reader first (invariant #6)
            }
            for aid in top
            if aid in by_id
        ]
    return {"kind": "articles", "items": rows, "total": total, "note": note}


def _ring_sibling_rows(db: Session, expand: object | None, seen: set[str]) -> list[dict]:
    """Keyword rows the PREFIX match cannot reach: the query's cross-language siblings.

    ``_keywords_group`` is ``normalized_term LIKE 'climate%'``, and ``climat``/``Klima``
    do not start with ``climate`` -- so before R1 the keyword group was blind to every
    other language the corpus holds the concept in. These rows are looked up by EXACT
    normalized term (one indexed probe each, a handful at most) and are LABELLED
    ``via_ring`` so the surface can say where they came from rather than mixing them into
    the prefix hits as though the user had typed them.

    Only siblings PRESENT IN THE CORPUS are returned: the ring lists members that may
    never have been collected, and offering one would be a result that leads nowhere.
    """
    if expand is None or not getattr(expand, "expansions", None):
        return []
    wanted: list[tuple[str, str]] = []  # (normalized sibling, ring id)
    for exp in expand.expansions:  # type: ignore[attr-defined]
        if not exp.applied:
            continue
        for sib in exp.siblings:
            if sib not in seen and sib not in {w for w, _ in wanted}:
                wanted.append((sib, exp.applied.ring_id))
    if not wanted:
        return []
    ring_of_term = dict(wanted)
    found = (
        db.query(Keyword)
        .filter(Keyword.normalized_term.in_([w for w, _ in wanted]))
        .order_by(Keyword.frequency.desc().nullslast(), Keyword.normalized_term)
        .limit(_PER_GROUP)
        .all()
    )
    return [
        {
            "term": k.term, "normalized_term": k.normalized_term,
            "frequency": k.frequency, "is_entity": bool(k.is_entity),
            "language": k.language,
            "via_ring": ring_of_term.get(k.normalized_term),
        }
        for k in found
    ]


def _range(column, prefix: str):
    return and_(column >= prefix, column < prefix[:-1] + chr(ord(prefix[-1]) + 1))


def _prefix_predicate(column, folded: str):
    """``column`` starts with ``folded``, as index RANGES the column's index can seek.

    ``col LIKE 'p%' ESCAPE '\\'`` is a full scan of the keyword table on SQLite (the escape clause stops the
    LIKE optimization): measured 45 ms flat at 400,000 keywords for any prefix length, on every keystroke.
    The range ``col >= p AND col < p+1`` measured 30 ms for one character, 5.7 ms for two and 1-3 ms from
    three.

    CASE: SQLite's LIKE ignores ASCII case, and the column is BINARY, so one range is not the same set.
    Two spellings are stored: casefolded words and entities, and ALL-CAPS acronyms (the extractor keeps
    their case: WHO is not who, extract.py). The predicate is the range of the folded prefix OR the range of
    its upper-case form, which covers both. KNOWN LIMIT: a term stored in some other mixed case (``WhO``)
    that LIKE would have matched is not matched; no code path stores one today.
    A prefix that is empty, or whose last character has no safe successor (the last code point, or the one
    before the surrogate block, whose successor cannot be bound), keeps the LIKE form."""
    if not folded or ord(folded[-1]) in (0xD7FF, 0x10FFFF):
        return column.like(_like_escape(folded) + "%", escape="\\")
    upper = folded.upper()
    if upper == folded or not upper or ord(upper[-1]) in (0xD7FF, 0x10FFFF):
        return _range(column, folded)
    return or_(_range(column, folded), _range(column, upper))


def _keywords_group(db: Session, q: str, expand: object | None = None) -> dict:
    base = db.query(Keyword).filter(_prefix_predicate(Keyword.normalized_term, q.casefold()))
    total = base.count()
    rows = (
        base.order_by(Keyword.frequency.desc().nullslast(), Keyword.normalized_term)
        .limit(_PER_GROUP)
        .all()
    )
    # S3 (keyword -> super-group navigation): the omnibar shows only _PER_GROUP=3
    # rows, so this batched reverse lookup is trivially cheap (cached index, no N+1).
    from src.analytics.supergroup_index import supergroups_for_keywords

    sg_by_term = supergroups_for_keywords(db, [(k.normalized_term, k.language) for k in rows])
    items: list[dict] = []
    for k in rows:
        item: dict = {
            "term": k.term, "normalized_term": k.normalized_term,
            "frequency": k.frequency, "is_entity": bool(k.is_entity),
            "language": k.language,
        }
        hits = sg_by_term.get(k.normalized_term, [])
        if hits:
            item["supergroups"] = hits
        items.append(item)
    siblings = _ring_sibling_rows(db, expand, {k.normalized_term for k in rows})
    note = "prefix match on the indexed normalized term"
    if siblings:
        # The total stays the PREFIX total. The sibling rows are a different question
        # (exact matches on the concept's other languages), so folding them into one
        # number would make a disclosed count describe two populations at once.
        note += f"; plus {len(siblings)} cross-language sibling(s) matched by concept"
    return {
        "kind": "keywords",
        "items": items + siblings,
        "total": total,
        "cross_language_items": len(siblings),
        "note": note,
    }


def _sources_group(db: Session, q: str) -> dict:
    pat = "%" + _like_escape(q) + "%"
    base = db.query(Source).filter(
        or_(Source.name.ilike(pat, escape="\\"), Source.domain.ilike(pat, escape="\\")),
        not_a_stand_in_source(),  # a repair's stand-in source is a place-holder, never a source to open
    )
    total = base.count()
    rows = base.order_by(Source.name).limit(_PER_GROUP).all()
    return {
        "kind": "sources",
        "items": [{"source_id": s.id, "name": s.name, "domain": s.domain} for s in rows],
        "total": total,
        "note": "name/domain contains-match over the (small) source catalog",
    }


_WIKI_DOMAIN_LIKE = "%wikipedia.org"  # the wiki corpus source convention (xx.wikipedia.org)
_WIKI_SCAN_CAP = 2000  # bound the wiki-membership scan over FTS hits (omnibar speed)


def _dump_hits(q: str) -> tuple[list[dict], bool, bool]:
    """Top BM25F matches in the user's DOWNLOADED-dump bodies (the #573-deferred
    dump-content search folded into the omnibar).

    Returns ``(items, available, more)``: ``available`` is False when no dump index has
    been built (honest empty state, never a fabricated result); ``more`` discloses that
    the dump holds additional matches beyond the ``_PER_GROUP`` shown (the omnibar's
    "how much matched is disclosed" contract — a cheap peek, one extra row fetched, since
    the dump index exposes no total). Each item is labelled a dump result (``dump: true``)
    and opens via the LOCAL dump reader (``/api/wiki/dumps/page``); the snapshot-as-of-the-
    dump-date honesty travels with it. Failures degrade to no dump results, never break
    the group.
    """
    from urllib.parse import quote

    from src.wiki.dump_index import search as dump_search

    try:
        # +1 so we can honestly disclose "more exist" without an (unavailable) full count.
        res = dump_search(q, limit=_PER_GROUP + 1)
        # A half-typed Boolean can make the dump FTS error; fall back to a quoted phrase,
        # exactly as the corpus path (search_ids) does above — never a mid-typing 400.
        if res.get("reason") == "search-error":
            res = dump_search('"' + q.replace('"', " ") + '"', limit=_PER_GROUP + 1)
    except Exception as exc:  # noqa: BLE001 - a dump-index hiccup must never break the omnibar
        log_failure(_LOG, f"omni dump search failed for {q!r}", exc, level=logging.WARNING)
        return [], False, False
    if res.get("reason") in ("no-index", "search-error", "exclusion-shape", "exclusions-only", "query-too-complex"):
        # no-index: nothing indexed yet. search-error: even the phrase retry failed
        # (a genuinely un-FTS-able query) -> no dump results, honestly, never a fake zero.
        return [], res.get("reason") != "no-index", False
    hits = res.get("items", [])
    more = len(hits) > _PER_GROUP
    items: list[dict] = []
    for it in hits[:_PER_GROUP]:
        w = (it.get("wiki") or "").strip()
        title = it.get("title") or ""
        items.append(
            {
                "dump": True,  # labelled: a downloaded-dump body match, not a corpus article
                "wiki": w,
                "title": title,
                "pageid": it.get("pageid"),
                "snippet": it.get("snippet"),
                # the LOCAL dump reader (a wikitext snapshot as of the dump date)
                "url": f"/api/wiki/dumps/page?wiki={quote(w)}&title={quote(title)}",
            }
        )
    return items, True, more


def _lane_hits(q: str) -> dict:
    """``R52``: the Wikipedia LANE's own held texts -- changed pages' latest texts and older
    versions of pages -- beside the corpus's Wikipedia articles, each hit naming its version.

    A labelled sub-list, like ``dump_items``, because these are not corpus articles until the
    operator adds one; the exact total and the index's one caveat travel with it. First hits
    only, without snippets or the queue's counts: the omnibar runs per keystroke, and the
    Search tab has them, with what the search covered.
    """
    from src.api.wiki_lane_search import search_lane

    try:
        out = search_lane(q, limit=_PER_GROUP, snippets=False, queue=False)
    except Exception as exc:  # noqa: BLE001 - the lane must never blank the omnibar
        log_failure(_LOG, f"omni lane search failed for {q!r}", exc, level=logging.WARNING)
        return {"available": False, "reason": "lane-unreadable", "items": [], "total": None}
    keep = ("available", "reason", "items", "total", "caveat", "error")
    return {k: out[k] for k in keep if k in out}


def _wiki_group(
    db: Session, q: str, hits: tuple[list[int], str, bool] | None = None
) -> dict:
    """Wikipedia: search the wiki ARTICLE CONTENT, not only watched-page titles
    (maintainer 2026-06-21). Wiki page text (WikiPage.baseline_text) is stored
    COMPRESSED, so content search runs over the FTS-indexed corpus articles produced by
    the watched-page -> corpus sync (source domain ``xx.wikipedia.org``). When no indexed
    wiki content matches, fall back to the watched-pages title catalog (the prior
    behaviour). Downloaded offline DUMP bodies are ALSO searched (via the dump FTS index,
    when built) and returned as a labelled ``dump_items`` sub-list."""
    # 1) content hits among Wikipedia-edition articles, in FTS rank order (bounded).
    #    Quarantine is excluded here for the same reason as the articles group: a wiki
    #    article the screening judged not-an-article must not come back through a
    #    different group of the same omnibar.
    ids = (hits if hits is not None else _fts_hits(db, q))[0]
    window = ids[:_WIKI_SCAN_CAP]
    content_items: list[dict] = []
    content_total = 0
    if window:
        wiki_set: set[int] = set()
        # Row 584: the Wikipedia-edition source ids first (the small sources table), then the window filtered on
        # ``source_id`` and ``id`` together, which idx_article_source_id answers on its own (covering): the join this
        # replaces looked each hit up in the articles table by rowid, reading up to 2,000 whole article rows. Same
        # predicate, same set: a NULL source_id or domain matches neither form, and no wiki source means no wiki hit.
        wiki_sources = [sid for (sid,) in db.query(Source.id).filter(Source.domain.like(_WIKI_DOMAIN_LIKE)).all()]
        for i in range(0, len(window) if wiki_sources else 0, 900):
            chunk = window[i : i + 900]
            for (aid,) in (
                db.query(Article.id)
                .filter(Article.source_id.in_(wiki_sources), Article.id.in_(chunk))
                .all()
            ):
                wiki_set.add(aid)
        ranked = [a for a in window if a in wiki_set]
        content_total = len(ranked)
        top = ranked[:_PER_GROUP]
        if top:
            got = (
                db.query(Article.id, Article.title, Article.published_at, Source.domain)
                .join(Source, Article.source_id == Source.id)
                .filter(Article.id.in_(top))
                .all()
            )
            by = {r[0]: r for r in got}
            for aid in top:
                if aid in by:
                    dom = by[aid][3] or ""
                    edition = dom.split(".", 1)[0] if dom.endswith("wikipedia.org") else ""
                    content_items.append(
                        {
                            "article_id": aid,
                            "title": by[aid][1],
                            "wiki": edition,
                            "url": f"/api/articles/{aid}/view",  # the LOCAL reader (invariant #6)
                            "published_at": pub.isoformat() if (pub := by[aid][2]) else None,
                        }
                    )
    # 2) downloaded-dump BODY matches (labelled dump results; honest empty when none).
    dump_items, dump_available, dump_more = _dump_hits(q)
    dump_note = " + downloaded-dump content" + (" (more available)" if dump_more else "") \
        if dump_items else ""

    # 3) watched-page TITLE catalog (fills remaining slots / the no-content fallback).
    pat = "%" + _like_escape(q) + "%"
    base = db.query(WikiPage).filter(WikiPage.title.ilike(pat, escape="\\"))
    if content_total:
        title_items = []
        if len(content_items) < _PER_GROUP:
            for p in base.order_by(WikiPage.title).limit(_PER_GROUP - len(content_items)).all():
                title_items.append({"page_id": p.id, "title": p.title, "wiki": p.wiki})
        capped = len(ids) > len(window)
        return {
            "kind": "wiki",
            "items": content_items + title_items,
            "total": content_total,
            # ``total`` here is how many of the SCANNED window are Wikipedia-edition
            # articles -- bounded by construction (making it exact would mean the
            # domain join over every match). So the bound travels as a FIELD, not only
            # as prose a renderer would have to sniff for: `bounded` says the number is
            # a floor, `scanned` says over how many ranked hits it was taken.
            "bounded": capped,
            "scanned": len(window),
            "dump_items": dump_items,
            "dump_available": dump_available,
            "dump_more": dump_more,
            "lane": _lane_hits(q),
            "note": "FTS5 content match over your Wikipedia corpus"
            + (" (within the top results)" if capped else "")
            + (" + watched-page titles" if title_items else "")
            + dump_note,
        }
    total = base.count()
    rows = base.order_by(WikiPage.title).limit(_PER_GROUP).all()
    return {
        "kind": "wiki",
        "items": [{"page_id": p.id, "title": p.title, "wiki": p.wiki} for p in rows],
        "total": total,
        "dump_items": dump_items,
        "dump_available": dump_available,
        "dump_more": dump_more,
        "lane": _lane_hits(q),
        "note": "title match over your watched-pages list (no indexed Wikipedia content matched)"
        + dump_note,
    }


def _law_group(db: Session, q: str) -> dict:
    pat = "%" + _like_escape(q) + "%"
    base = db.query(LawDocument.id, LawDocument.title, LawDocument.jurisdiction).filter(LawDocument.title.ilike(pat, escape="\\"))
    total = base.count()
    rows = base.order_by(LawDocument.title).limit(_PER_GROUP).all()
    return {
        "kind": "law",
        "items": [
            {"document_id": d.id, "title": d.title, "jurisdiction": d.jurisdiction}
            for d in rows
        ],
        "total": total,
        "note": "title contains-match over your tracked law documents",
    }


def _places_group(db: Session, q: str) -> dict:
    """S05-03 (Q818: a Place is «searchable and indexed»): the Places this machine holds.

    BOUNDED BY CONSTRUCTION, the rule this surface lives by: a Place row exists only for a
    place the corpus MENTIONS and the gazetteer resolves (``src/entities/places.py``), so the
    table grows with the corpus's vocabulary of places, never with its article count. Names in
    every language either source gives are matched: OSM's own, and Wikidata's labels.
    """
    from src.entities.places import search_places

    found = search_places(db, q, limit=_PER_GROUP)
    out = {
        "kind": "places",
        "items": found["items"],
        "total": found["total"],
        "note": "name contains-match over the places your corpus mentions and the notable places of the "
                "OpenStreetMap countries you read (OpenStreetMap and Wikidata names)",
    }
    # S05-04 S5 (Q817): every other named place of those countries, as rows behind the same
    # facet, from the lane's name index (an FTS index: bounded like the rest of the omnibar).
    # A notable object already listed as a Place is not listed twice.
    try:
        from src.osm.places import search_names

        shown = {it["id"] for it in found["items"]}
        rows = search_names(q, limit=_PER_GROUP)
        out["osm"] = {
            "items": [r for r in rows["items"] if r["object"] not in shown],
            "total": rows["total"],
            "note": "name match over the places, places with metadata and administrative areas of the "
                    "OpenStreetMap countries you read",
        }
    except Exception as exc:  # noqa: BLE001 - a locked lane leaves the corpus's Places in place
        log_failure(_LOG, "omni: the OSM name index could not be read", exc, level=logging.WARNING)
    return out


# ---- events + Help-document content (the omnibar's last two REMAINING groups) ---- #
#
# BOTH ARE BOUNDED BY CONSTRUCTION, and that is why they are allowed on a surface whose
# opening promise is "never scan-on-type". Neither grows with the user's corpus: the
# events catalogue is a 154-entry file that SHIPS with the app (already lru_cached and
# resident), and the Help documents are the ten files the API's own allow-list serves
# (~600 KB of markdown, indexed once on first use and cached). Contrast the keyword
# table, which reaches 406,723 rows on a real corpus -- that is the population a
# contains-match may NOT be run over per keystroke, and the reason typo tolerance is
# parked on an index decision rather than built.
#
# MEASURED 2026-09-09 in this sandbox (py3.13), after the app import that production has
# already paid: the docs index builds in 28 ms ONCE over 6,512 prose lines, then a search
# costs 1.4-1.8 ms; the events search costs 0.3 ms over 154 entries. Stated as a dated
# measurement rather than pinned by a test, because a wall-clock assertion is a flake on
# someone else's machine -- what IS pinned below is the bounded-ness those numbers follow
# from: the index is built once, and neither group touches the keyword table.


def _events_group(db: Session, q: str) -> dict:
    """The curated world-events agenda, matched on what the catalogue ASSERTS."""
    from src.events.catalog import agenda

    needle = q.casefold()
    rows = agenda()  # enriched with next_occurrence, soonest-first; the tab's own order
    matched = [
        e for e in rows
        if needle in str(e.get("title", "")).casefold()
        or needle in str(e.get("category", "")).casefold()
        or needle in str(e.get("country", "")).casefold()
        or any(needle in str(t).casefold() for t in (e.get("tags") or []))
    ]
    items = [
        {
            "title": e.get("title"),
            "category": e.get("category"),
            "country": e.get("country"),
            "next_occurrence": e.get("next_occurrence"),
            # Carried, never inferred: a movable summit has no exact date and says so,
            # exactly as the agenda tab renders it. An absent date is not a missing
            # field to fill in -- it is the catalogue declining to fabricate one.
            "confirmed": bool(e.get("confirmed")),
        }
        for e in matched[:_PER_GROUP]
    ]
    return {
        "kind": "events",
        "items": items,
        "total": len(matched),
        "note": (
            "contains-match over the curated events catalogue (title, category, country, "
            "tags) -- asserted by the catalogue, never deduced; a movable date stays "
            "unconfirmed"
        ),
    }


@lru_cache(maxsize=1)
def _docs_index() -> tuple[tuple[str, str, str, str, str], ...]:
    """(slug, title, heading, anchor, line) for every prose line of every SERVED doc.

    Read from the API's own ``_DOCS`` allow-list rather than a glob or a list here, so a
    new Help document becomes searchable on the commit that publishes it and an unserved
    repo document never leaks into results the reader cannot open. Built once, on the
    first search that needs it -- never at import, since most sessions never search docs.
    """
    import re as _re

    from src.api.main import _DOCS
    from src.paths import repo_root

    out: list[tuple[str, str, str, str, str]] = []
    for slug, meta in _DOCS.items():
        path = repo_root() / "docs" / meta["file"]
        try:
            text = path.read_text("utf-8")
        except OSError:  # a doc that is not on disk is skipped, never a blank omnibar
            continue
        heading, anchor = "", ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            head = _re.match(r"^#{1,6}\s+(.*)$", line)
            if head:
                heading = head.group(1).strip()
                anchor = _slugify_heading(heading)
                continue
            if line.startswith(("```", "|", ">")):
                continue  # code fences, tables and quotes are not prose
            out.append((slug, str(meta.get("title") or slug), heading, anchor, line))
    return tuple(out)


def _slugify_heading(raw: str) -> str:
    """The renderer's anchor convention (mirrors ``slugifyHeading`` in app-settings.js):
    strip markdown marks, lowercase, DELETE anything that is not a letter/number/
    underscore/hyphen/space, then one hyphen per SURVIVING space -- so a deleted "&"
    leaves two. Pinned by tests/test_help_doc_anchors_resolve.py."""
    import re as _re

    t = _re.sub(r"`([^`]+)`", r"\1", raw)
    t = _re.sub(r"\*\*([^*]+)\*\*", r"\1", t)
    t = _re.sub(r"(^|[^*])\*([^*]+)\*", r"\1\2", t)
    t = _re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = "".join(c for c in t.lower() if c.isalnum() or c in "_- ")
    return _re.sub(r"^-+|-+$", "", t.replace(" ", "-")) or "section"


_DOC_SNIPPET = 160


def _docs_group(db: Session, q: str) -> dict:
    """Search INSIDE the Help documents, not only their titles.

    The palette already offered the documents by name; a reader who remembers a phrase
    and not which document holds it had nowhere to type it. The hit carries the heading
    it sits under and that heading's ANCHOR, so the result opens at the passage rather
    than at the top of a 3,000-line manual."""
    needle = q.casefold()
    hits = [row for row in _docs_index() if needle in row[4].casefold()]
    items = []
    for slug, title, heading, anchor, line in hits[:_PER_GROUP]:
        text = line if len(line) <= _DOC_SNIPPET else line[: _DOC_SNIPPET - 1] + "\u2026"
        items.append(
            {"slug": slug, "title": title, "heading": heading, "anchor": anchor, "snippet": text}
        )
    return {
        "kind": "docs",
        "items": items,
        "total": len(hits),
        "note": (
            "contains-match over the prose of the Help documents the app serves "
            "(headings carried so a hit opens at its passage); code blocks, tables and "
            "quotes are excluded"
        ),
    }


@router.get("/omni")
def omni(
    q: str = Query(min_length=2, max_length=200),
    expand: bool = True,
    ui_lang: str | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """Federated first-hits for the omnibar. Index-backed; totals disclosed.

    S2.4 guard: the omnibar fires per debounced keystroke and runs ONE full FTS
    search (``_fts_hits``, shared by the articles and wiki groups) — on a large corpus
    a 2-char term matches most of it. ``guarded_read`` collapses identical concurrent keystrokes to ONE compute
    (single-flight) + a concurrency cap + a statement deadline, so a burst can never
    pile onto the one SQLCipher connection. Because the omnibar must NEVER blank, a
    busy/timeout DEGRADES to an honest empty-with-note payload (never a 429/503)."""
    q = " ".join(q.split())
    _method = (
        "index-backed federation: FTS5 for articles, the normalized-term index "
        "for keywords, bounded catalog tables for the rest; first "
        f"{_PER_GROUP} per group with the true totals disclosed"
    )

    # R1 (2026-09-05): ONE expander per request, shared by every group that needs it, so
    # the articles ids, the exact total, the keyword siblings and the sentence describing
    # them all come from the same object and cannot disagree. ON by default per the
    # ruling; `expand=false` is the "narrow to the literal term" click.
    expander = None
    if expand:
        from src.analytics.equivalence import QueryExpander

        expander = QueryExpander(prefer_language=(ui_lang or "").strip().casefold() or None)

    def _compute() -> dict:
        groups = []
        # ONE corpus FTS search shared by the two groups that need it (articles, wiki)
        # instead of the same ranked fetch run twice per keystroke. A failure here is
        # handled exactly like a per-group failure: the omnibar must never blank.
        try:
            hits = _fts_hits(db, q, expander)
        except Exception as exc:  # noqa: BLE001 - the FTS layer must never blank the omnibar
            log_failure(_LOG, f"omni fts search failed for {q!r}", exc, level=logging.WARNING)
            hits = ([], q, False)
        for fn in (_articles_group, _keywords_group, _sources_group, _wiki_group,
                   _places_group, _law_group, _events_group, _docs_group):
            try:
                # Only the two FTS-backed groups take the shared hits; the catalog
                # groups (keywords/sources/law) run their own bounded index queries.
                # The keyword group takes the expander instead: its prefix match cannot
                # reach a sibling in another language, so it looks them up by exact term.
                if fn in (_articles_group, _wiki_group):
                    groups.append(fn(db, q, hits, expander) if fn is _articles_group else fn(db, q, hits))
                elif fn is _keywords_group:
                    groups.append(fn(db, q, expander))
                else:
                    groups.append(fn(db, q))
            except Exception as exc:  # noqa: BLE001 - one group must never blank the omnibar
                log_failure(_LOG, f"omni group {fn.__name__} failed", exc, level=logging.WARNING)
        out = {"q": q, "per_group": _PER_GROUP, "groups": groups, "method": _method}
        # R1: stated on the surface, never silent -- expansion changed which articles
        # matched. Absent when no typed term touched a ring.
        disclosure = expander.disclosure() if expander is not None else None
        if disclosure is not None:
            out["cross_language"] = disclosure
        return out

    def _degraded(_exc) -> dict:
        return {
            "q": q,
            "per_group": _PER_GROUP,
            "groups": [],
            "method": _method,
            "degraded": "search is under load — results are momentarily unavailable; try again",
        }

    from src.api.heavy import guarded_read

    return guarded_read(
        db, f"omni|{q}", _compute, on_timeout=_degraded, on_busy=_degraded
    )


# --------------------------------------------------------------------------- #
# The search re-index (S04-07 S8; Q506 🔒 = b, Q507 = a). New articles are indexed with
# Arabic folded and Chinese/Japanese split into words; this job brings the articles indexed
# before that to the same shape. A background DB-writer job (kind "search-reindex"),
# pausable and resumable from the task manager. Refusals answer with a CODE, never text.
# --------------------------------------------------------------------------- #


@router.post("/index-job")
def search_index_job() -> dict:
    """Start the search re-index, or continue a paused one. 409 with a code when running."""
    from src.database.fts_reindex import (
        REFUSED_WORKER_NOT_STARTED,
        SearchReindexRefused,
        get_search_reindex_manager,
        refusal_code,
    )

    mgr = get_search_reindex_manager()
    try:
        return mgr.start()
    except SearchReindexRefused:
        raise HTTPException(status_code=409, detail={"code": refusal_code(mgr)}) from None
    except RuntimeError as exc:
        # The worker thread could not start (R393). AFTER the refusal's clause: ``SearchReindexRefused`` is a ``RuntimeError``. A code, not the
        # exception's words: nothing an exception carries reaches a response on these routes, so the words go to the log (the 500 handler
        # used to put them there, and the diagnostics panel tells the operator "the log has the details").
        log_failure(_LOG, "search re-index start refused: the worker thread could not start", exc, level=logging.WARNING)
        raise HTTPException(status_code=409, detail={"code": REFUSED_WORKER_NOT_STARTED}) from None


@router.get("/index-job/status")
def search_index_job_status() -> dict:
    """Live state of the (single) search re-index job, for the UI and /api/jobs."""
    from src.database.fts_reindex import get_search_reindex_manager

    return get_search_reindex_manager().status()


@router.get("/index-job/report")
def search_index_job_report() -> dict:
    """The report the last COMPLETED run wrote (the gate's before/after); 404 before one."""
    from src.database.fts_reindex import last_report

    report = last_report()
    if report is None:
        raise HTTPException(status_code=404, detail={"code": "no-report"})
    return report


@router.post("/index-job/{action}")
def search_index_job_action(action: str) -> dict:
    """Pause / resume / cancel the search re-index."""
    from src.database.fts_reindex import (
        REFUSED_WORKER_NOT_STARTED,
        SearchReindexRefused,
        get_search_reindex_manager,
        refusal_code,
    )

    mgr = get_search_reindex_manager()
    if action == "pause":
        mgr.pause()
        return mgr.status()
    if action == "resume":
        try:
            return mgr.resume()
        except SearchReindexRefused:
            raise HTTPException(status_code=409, detail={"code": refusal_code(mgr)}) from None
        except RuntimeError as exc:  # the worker thread could not start (R393); after the refusal's clause, which is a RuntimeError too
            log_failure(_LOG, "search re-index resume refused: the worker thread could not start", exc, level=logging.WARNING)
            raise HTTPException(status_code=409, detail={"code": REFUSED_WORKER_NOT_STARTED}) from None
    if action == "cancel":
        mgr.cancel()
        return mgr.status()
    raise HTTPException(status_code=400, detail={"code": "unknown-action"})
