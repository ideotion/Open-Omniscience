"""Home "Latest in your corpus" — recency LENS with transparent substance FILTERS (S1).

A "latest news" surface for the redundant Home launchpad (invariant #8) that avoids
very short click-bait WITHOUT reweighting the corpus and WITHOUT a quality/click-bait
score. Two hard framings the maintainer set (docs/FUTURE_DEVELOPMENTS.md → "Home
'Latest in your corpus' section"):

  1. A recency LENS, never a reweighting — order by ``created_at`` (collection time,
     un-spoofable), NOT ``published_at`` (a publisher can back-date). Cross-time recall
     stays sacred: this is a view, not a re-ranking of the whole corpus.
  2. The substance gate is a TRANSPARENT FILTER, never a score — TWO gates the user
     sets AND sees (≥ min words AND ≥ min cited-sources), each shown article carrying
     its REAL values. Nothing is labelled "click-bait"; the reader judges.

Honesty baked in:
  * SCRIPT-AWARE length: ``word_count = len(text.split())`` is meaningless for the
    unsegmented languages (zh/ja/th) — they (and articles whose word_count is unknown)
    BYPASS the word gate and are FLAGGED, so a long Chinese article is never dropped as
    "too short" on a segmentation artifact.
  * NEAR-DUP COLLAPSE: wire reprints of one story are collapsed into the single freshest
    copy (``src/signals/near_dup``), so the latest strip is distinct stories, not five
    copies of the same AP wire. Each survivor reports how many copies it absorbed and
    which other sources ran it (transparency, not a score).
  * The cited-source count (outbound external links) is an APPROXIMATION — a tunable
    filter, gameable by link-stuffing, content-type-dependent — never a truth signal.

Perf (codec-decrypt lesson): the candidate scan is a BOUNDED per-row read (the newest
``scan_cap`` articles in the window). It selects only the gate/display columns and never
the content blob, but the gate columns (``word_count``, ``language``) sit AFTER
``content`` in the record, so each is a real per-row read (a page decrypt on an
encrypted store) — the same bounded row scan the article-length diagnostic does, capped
at ``scan_cap`` and cached at the endpoint. It is NEVER the pathological
``keyword_mentions -> articles`` join the ledger warns against. The cited-source counts
come from ``article_links`` (no article content); article CONTENT is read only for the
near-dup collapse, and only for the freshest ``near_dup_cap`` survivors. (A covering
index over the gate columns would make the candidate scan index-only, but a wide index
on the hot ``articles`` table would tax the scrape write path — the bounded+cached scan
is the cheaper trade for a Home surface; ``scan_cap`` keeps the worst case small.)

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os as _os
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from src.analytics.link_reading import READ_NOW, as_before, holds_older
from src.analytics.managed import UNSEGMENTED
from src.database.models import Article, ArticleLink, Source
from src.database.source_names import shown_source_name
from src.ingest.feed_entry_date import feed_date_fields
from src.utils.url_utils import fetched_host_fields

_SQL_IN_CHUNK = 900  # stay under the SQLite bound-variable limit

# Near-dup collapse compares a bounded PREFIX of each body, not the whole blob (D1 / P1.4).
# On the SQLCipher store a full-content read decrypts every overflow page of every candidate
# — 300 articles x tens of KB — which defeated the scan caps and measured 59 s at 268 K
# articles. Wire reprints share the lede, so a leading-chars prefix keeps the signal while
# bounding the per-row decrypt to the first page(s). OO_LATEST_NEARDUP_PREFIX_CHARS overrides.
def _neardup_prefix_chars() -> int:
    try:
        return max(500, int(_os.getenv("OO_LATEST_NEARDUP_PREFIX_CHARS", "4000")))
    except (TypeError, ValueError):
        return 4000


def _split_tags(tags: str | None) -> list[str]:
    """A source's comma-separated tags -> a lowercase list (order preserved, deduped)."""
    if not tags:
        return []
    out: list[str] = []
    for t in tags.split(","):
        s = t.strip().lower()
        if s and s not in out:
            out.append(s)
    return out


def _iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


def latest_articles(
    session: Session,
    *,
    limit: int = 20,
    window_days: int = 30,
    min_words: int = 0,
    min_sources: int = 0,
    content_type: str | None = None,
    tag: str | None = None,
    collapse: bool = True,
    facets: bool = True,
    scan_cap: int = 300,
    near_dup_cap: int = 300,
) -> dict:
    """The newest articles in the corpus that pass the user's transparent gates.

    Ordered by ``created_at`` DESC (recency), filtered by ``min_words`` AND
    ``min_sources`` (both shown), optionally scoped to a content type / source tag,
    with near-identical wire reprints collapsed into the freshest copy. Counts only,
    NO score.
    """
    limit = max(1, min(int(limit), 100))
    window_days = max(1, min(int(window_days), 3650))
    min_words = max(0, int(min_words))
    min_sources = max(0, int(min_sources))
    scan_cap = max(1, min(int(scan_cap), 2000))
    near_dup_cap = max(0, min(int(near_dup_cap), 1000))
    ct = (content_type or "").strip().lower() or None
    tg = (tag or "").strip().lower() or None

    since = datetime.now(UTC) - timedelta(days=window_days)

    # Small source metadata map (the sources table is tiny): display info + the tag list.
    srcinfo: dict[int, dict] = {}
    for sid, name, domain, stype, tags in session.query(
        Source.id, Source.name, Source.domain, Source.source_type, Source.tags
    ):
        srcinfo[sid] = {
            "name": shown_source_name(name, domain),
            "domain": domain,
            "source_type": (stype or "news"),
            "tags": _split_tags(tags),
        }

    meta = {
        "returned": 0,
        "scanned": 0,
        "scan_capped": False,
        "candidates_after_gates": 0,
        "collapsed_total": 0,
        "collapse_bounded": False,
        "window_days": window_days,
        "gates": {"min_words": min_words, "min_sources": min_sources},
        "filters": {"content_type": ct, "tag": tg},
        "collapse": collapse,
        "articles": [],
    }
    if facets:
        opts = _facet_options(session, since)
        meta["available_content_types"] = opts[0]
        meta["available_tags"] = opts[1]

    # A tag scoped to zero sources means an empty (honest) result — never a guess.
    tag_source_ids: list[int] | None = None
    if tg is not None:
        tag_source_ids = [sid for sid, info in srcinfo.items() if tg in info["tags"]]
        if not tag_source_ids:
            return {**meta, **_method_caveat(scan_cap, near_dup_cap)}

    # Candidate rows: gate/display columns, newest first, bounded to scan_cap. Reading the
    # trailing gate column `word_count` (it sits AFTER `content` in the record) already
    # decrypts each candidate's content overflow pages on the SQLCipher store — so when
    # near-dup collapse is on we FOLD a bounded content PREFIX into this SAME scan
    # (``func.substr``, cheap once the pages are decrypted anyway, ~+5 ms/300 rows measured).
    # That eliminates the near-dup pass's SEPARATE full-content read, which re-decrypted the
    # same pages a second time and defeated the scan caps (the field's 59 s at 268 K
    # articles — verified: two-query 92 ms vs folded 51 ms per 300 rows). Never the full blob
    # (bounded to `prefix_chars`), never the keyword_mentions -> articles join.
    prefix_chars = _neardup_prefix_chars()
    want_prefix = collapse and near_dup_cap > 0
    cols: list[Any] = [
        Article.id, Article.source_id, Article.title,
        Article.created_at, Article.published_at, Article.language, Article.word_count,
        Article.fetched_host,  # queue item 61: where the page was fetched from (word_count already reads past content)
        Article.feed_entry_published_at,  # row 457 (R847): the feed's date, for a page with none of its own (the last column)
    ]
    if want_prefix:
        cols.append(func.substr(Article.content, 1, prefix_chars))
    cand_q = session.query(*cols).filter(Article.created_at >= since)
    if ct is not None:
        cand_q = cand_q.join(Source, Article.source_id == Source.id).filter(
            func.lower(func.coalesce(Source.source_type, "news")) == ct
        )
    if tag_source_ids is not None:
        cand_q = cand_q.filter(Article.source_id.in_(tag_source_ids))
    rows = (
        cand_q.order_by(Article.created_at.desc(), Article.id.desc()).limit(scan_cap).all()
    )
    meta["scanned"] = len(rows)
    meta["scan_capped"] = len(rows) >= scan_cap

    # Cited-source (outbound external link) count per scanned article — cheap, no decrypt.
    # The gate asks only for the links the old way of reading finds (R1265), so it asks the same of an old and a new article;
    # the number shown is every link the article has, and an older article says that some may be missing.
    ids = [r[0] for r in rows]
    link_count: dict[int, tuple[int, int, bool]] = {}
    for i in range(0, len(ids), _SQL_IN_CHUNK):
        chunk = ids[i : i + _SQL_IN_CHUNK]
        for aid, n_links, n_before, n_now in (
            session.query(ArticleLink.article_id, func.count(ArticleLink.id), func.count(ArticleLink.id).filter(as_before()),
                          func.count(ArticleLink.id).filter(ArticleLink.classification.in_(READ_NOW)))
            .filter(ArticleLink.link_type == "external", ArticleLink.article_id.in_(chunk))
            .group_by(ArticleLink.article_id)
        ):
            link_count[aid] = (int(n_links), int(n_before), not n_now)

    # An article without a link may have lost all of them, where the library holds articles read the old way.
    no_link = (0, 0, len(link_count) < len(ids) and holds_older(session))

    # Apply the two transparent gates, preserving recency order.
    candidates: list[dict] = []
    for row in rows:
        aid, sid, title, created, published, lang, wc, fetched, feed_date = row[:9]
        body_prefix = row[9] if want_prefix else None  # the folded near-dup prefix, or None
        base = (lang or "").split("-", 1)[0].strip().lower()
        unseg = base in UNSEGMENTED
        cited, gate_count, read_before = link_count.get(aid, no_link)
        if gate_count < min_sources:
            continue
        # Word gate is SCRIPT-AWARE: unsegmented languages and unknown word_count
        # bypass it (flagged), so a segmentation artifact never reads as click-bait.
        if min_words > 0 and not unseg and wc is not None and wc < min_words:
            continue
        info = srcinfo.get(sid, {})
        candidates.append(
            {
                "id": aid,
                "title": title,
                "url": f"/api/articles/{aid}/view",  # the LOCAL reader (invariant #6)
                "created_at": _iso(created),
                "published_at": _iso(published),
                **feed_date_fields(published, feed_date),
                "language": lang,
                "unsegmented": unseg,
                "word_count": wc,
                "cited_sources": cited,
                "links_read_before": read_before,  # stored before every link of a page was read: some may be missing
                # Queue item 61: where the page was fetched from, and whether that is another site than the source's.
                **fetched_host_fields(fetched, info.get("domain")),
                "source": {
                    "name": info.get("name"),
                    "domain": info.get("domain"),
                    "source_type": info.get("source_type", "news"),
                    "tags": info.get("tags", []),
                },
                "_source_domain": info.get("domain"),
                "_body_prefix": body_prefix,  # internal: near-dup input, stripped from output
            }
        )
    meta["candidates_after_gates"] = len(candidates)

    # Near-dup collapse: cluster the freshest survivors on the body PREFIX already fetched
    # in the candidate scan (NO second content read), then keep the FIRST (= freshest,
    # recency order) member of each cluster and fold the rest into it. Wire reprints share
    # the lede, so the prefix carries the signal; a compressed body (content NULL) falls back
    # to title-only near-dup for that row (disclosed — no ingest path compresses today).
    cluster_of: dict[str, str] = {}
    if want_prefix and len(candidates) >= 2:
        subset = candidates[:near_dup_cap]
        meta["collapse_bounded"] = len(candidates) > near_dup_cap
        meta["collapse_prefix_chars"] = prefix_chars
        docs: dict[str, str] = {}
        for c in subset:
            title = c["title"] or ""
            body = c.get("_body_prefix") or ""
            docs[str(c["id"])] = (title + "\n" + body).strip()
        if len([d for d in docs.values() if d]) >= 2:
            from src.signals.near_dup import near_duplicate_clusters

            result = near_duplicate_clusters(docs, threshold=0.7)
            for cl in result.clusters:
                for m in cl.members:
                    cluster_of[m] = cl.representative

    emitted: list[dict] = []
    by_cluster: dict[str, dict] = {}
    collapsed_total = 0
    for c in candidates:
        key = cluster_of.get(str(c["id"]))
        if key is not None and key in by_cluster:
            story = by_cluster[key]
            story["duplicates_collapsed"] += 1
            collapsed_total += 1
            dom = c.get("_source_domain")
            own = (story.get("source") or {}).get("domain")
            # "also reported by" = OTHER sources — never the survivor's own outlet
            # re-scraping/re-posting the same story (that would overstate spread).
            if dom and dom != own and dom not in story["also_reported_by"]:
                story["also_reported_by"].append(dom)
            continue
        if len(emitted) >= limit:
            # Enough distinct stories; keep scanning only to attach dups of shown ones.
            continue
        story = {k: v for k, v in c.items() if k not in ("_source_domain", "_body_prefix")}
        story["duplicates_collapsed"] = 0
        story["also_reported_by"] = []
        if key is not None:
            by_cluster[key] = story
        emitted.append(story)

    meta["articles"] = emitted
    meta["returned"] = len(emitted)
    meta["collapsed_total"] = collapsed_total
    return {**meta, **_method_caveat(scan_cap, near_dup_cap)}


def _facet_options(session: Session, since: datetime) -> tuple[dict[str, int], list[dict]]:
    """Content-type + tag options present in the recent window (independent of the
    active filters), so a UI can offer every channel/tag the window contains. Counts
    only; per-source counts read from indexes alone, folded onto the small sources table."""
    # Counted per source from two indexes and folded onto the small sources table here
    # (field test 2026-11-14 row 59: the joins read every article ROW in the window,
    # text included, and with the candidate read this route answered 503 at the 60 s
    # deadline after an unlock; see ``src.analytics.source_article_counts``). The same
    # numbers: COALESCE(source_type, 'news') as the GROUP BY spelled it (so '' stays
    # ''), a source with NULL tags offers no tag, and an article whose source row is
    # missing is left out as the inner join left it out.
    from src.analytics.source_article_counts import counts_by_source_since

    per_source = counts_by_source_since(session, since)
    meta_of = {sid: (stype, tags) for sid, stype, tags in session.query(Source.id, Source.source_type, Source.tags)}
    type_counts: dict[str, int] = {}
    tag_counts: dict[str, int] = {}
    for sid, c in per_source.items():
        if sid not in meta_of:
            continue
        stype, tags = meta_of[sid]
        tkey = "news" if stype is None else stype
        type_counts[tkey] = type_counts.get(tkey, 0) + int(c)
        if tags is not None:
            for t in _split_tags(tags):
                tag_counts[t] = tag_counts.get(t, 0) + int(c)

    types = dict(sorted(type_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    tags_out = [
        {"tag": t, "articles": n}
        for t, n in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:40]
    ]
    return types, tags_out


def _method_caveat(scan_cap: int, near_dup_cap: int) -> dict:
    return {
        "method": (
            "Newest first by created_at (collection time, un-spoofable — never the "
            "publisher's claimed published_at) within the window. Each shown story "
            "passes your gates (word_count AND cited-source count: for an article read since the app finds every "
            "link of a page, the gate counts only those the earlier way finds too, so that old and new articles are asked "
            "the same, while the number shown is all of them); near-identical wire "
            "reprints are collapsed into the freshest copy. The scan is bounded to the "
            f"{scan_cap} newest candidates; near-dup collapse compares at most {near_dup_cap} "
            f"of them on the first {_neardup_prefix_chars()} characters of each body (the "
            "shared lede that identifies a reprint) — so a rewrite that changes the opening "
            "but keeps the body may not be collapsed."
        ),
        "caveat": (
            "Counts only, never a score — a recency LENS with transparent substance "
            "FILTERS, not a reweighting of your corpus and not a quality judgement; a "
            "short article is not necessarily click-bait, a long or well-linked one not "
            "necessarily good. word_count is unreliable for unsegmented languages "
            "(zh/ja/th) and unknown ones, which bypass the word gate (flagged). The "
            "cited-source count (outbound external links) is a gameable approximation."
        ),
    }
