"""
Wikipedia tracking orchestrator: baseline + store new revisions as deltas.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

On first sight of a watched page we store ONE compressed full-text baseline and
record its current revid; thereafter we only store *new* revisions as diffs +
signed byte deltas + honest flags (+ optional ORES). Re-polling stores nothing
for unchanged pages, so cosmetic-edit redundancy is avoided by construction.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from src.database.models import WikiPage, WikiRevision
from src.monitoring.secret_scrub import log_failure
from src.safety.transport_watch import TransportStopped
from src.wiki.flagging import flag_revision
from src.wiki.mediawiki import diff_summary

_LOG = logging.getLogger(__name__)
_BURST_WINDOW = timedelta(hours=24)


def ensure_page(
    session: Session, wiki: str, title: str, *, category: str | None = None
) -> WikiPage:
    """Get or create a watched page row for (wiki, title).

    ``wiki`` is validated (not just normalised) here, defensively, in addition to
    the API-boundary check ``add_page`` already does — this is the sole write path
    into ``WikiPage`` and its stored code later flows unescaped into a live fetch
    URL (``mediawiki.api_endpoint``), so any current or future caller gets the same
    path/URL-injection protection without having to remember to validate first.
    Raises ``ValueError`` for a malformed code (see ``validate_wiki_code``).
    """
    from src.wiki.dumps import validate_wiki_code

    wiki = validate_wiki_code(wiki or "en")
    title = title.strip()
    page = session.query(WikiPage).filter_by(wiki=wiki, title=title).first()
    if page is None:
        page = WikiPage(wiki=wiki, title=title, category=category, watched=True)
        session.add(page)
        session.commit()
    return page


def _burst_count(new_revs: list[dict], rev: dict) -> int:
    ts = rev.get("timestamp")
    if not isinstance(ts, datetime):
        return 0
    return sum(
        1
        for r in new_revs
        if isinstance(r.get("timestamp"), datetime) and abs(r["timestamp"] - ts) <= _BURST_WINDOW
    )


def _refuse_if_stopped(session: Session, epoch: int) -> None:
    """Roll back and raise the switch's own refusal when a Stop touched this page's window (R617, R614): see :func:`update_page`."""
    # R772(a): a transport change inside the page's window, asked first so it is named as one. The enrichment fetches fail open, so a text, diff or score
    # fetch the change stopped would otherwise be stored as missing and ``last_revid`` moved past it; the page is asked again next time.
    from src.safety.transport_watch import current_run

    run = current_run()
    reason = run.stop_reason() if run is not None else None
    if reason is not None:
        session.rollback()
        raise TransportStopped(reason)
    from src.ingest import kill_switch_engaged_since

    if kill_switch_engaged_since(epoch):
        from src.ingest.fetch_verdict import KILL_SWITCH_REFUSAL
        from src.safety.fetcher import NetworkBlocked

        session.rollback()
        raise NetworkBlocked(KILL_SWITCH_REFUSAL)


def update_page(
    session: Session,
    client,
    page: WikiPage,
    *,
    ores_client=None,
    max_new: int = 50,
    fetch_diffs: bool = True,
) -> dict:
    """Fetch and store new revisions for one page. Returns a small tally.

    A Stop inside the page's window (R617, the R614 epoch taken here, before the first request) stores nothing: the enrichment fetches
    below fail open, so a categories, text, diff or ORES fetch the Stop refused or cut would otherwise be committed as a revision with no
    text, diff or score, and ``last_revid`` moved past it for good. The page is rolled back and :class:`NetworkBlocked` raised, which
    :func:`track_watched` already counts as ``skipped_offline``; the page keeps its old revid and is asked again. The cost: a genuine
    enrichment failure that shares the window with a Stop is asked again too."""
    from src.ingest import kill_switch_epoch

    epoch = kill_switch_epoch()
    now = datetime.now(UTC)

    # First contact: store a single baseline snapshot and start tracking from here.
    if page.baseline_revid is None:
        cur = client.fetch_current_text(page.wiki, page.title)
        if cur.get("missing"):
            # A typo / renamed / deleted page must be SAID, not silently pending
            # forever (live test 2026-06-10). The flag drives a loud UI badge.
            page.missing = True
            page.last_checked_at = now
            session.commit()
            return {"page": page.title, "new": 0, "flagged": 0, "missing": True}
        if cur.get("revid"):
            page.missing = False
            page.baseline_revid = cur["revid"]
            page.baseline_text = cur.get("text") or ""
            page.last_revid = cur["revid"]
            page.pageid = cur.get("pageid")
            # The article's real Wikipedia categories — for classification when
            # the watchlist grows large. Best-effort: never blocks the baseline.
            try:
                cats = client.fetch_categories(page.wiki, page.title)
                if cats:
                    page.wiki_categories = json.dumps(cats[:50], ensure_ascii=False)
            except TransportStopped:
                raise  # R772(a): a transport change ends the page (rolled back by the caller), never a missing enrichment
            except Exception as exc:  # noqa: BLE001
                log_failure(_LOG, f"category fetch failed for tracked page {page.id}", exc, level=logging.WARNING, quotes_input=True)
        _refuse_if_stopped(session, epoch)  # R617: a baseline a Stop cut short is not stored
        page.last_checked_at = now
        session.commit()
        return {"page": page.title, "new": 0, "flagged": 0, "baseline": True}

    revs = client.fetch_revisions(page.wiki, page.title, limit=max_new)
    last = page.last_revid or 0
    new = sorted((r for r in revs if (r.get("revid") or 0) > last), key=lambda r: r["revid"])
    size_by_revid = {r["revid"]: r.get("size") for r in revs if r.get("revid")}

    # Per-revision FULL TEXT (maintainer-agreed 2026-06-12): one batched call
    # for all new revids — exact versions become locally materializable. A
    # fetch failure stores the revisions without text (honest partial, said
    # in the row by its NULL) rather than dropping them.
    texts_by_revid: dict[int, str] = {}
    if new:
        try:
            texts_by_revid = client.fetch_revision_texts(
                page.wiki, [r["revid"] for r in new]
            )
        except TransportStopped:
            raise  # R772(a): a transport change ends the page (rolled back by the caller), never a missing enrichment
        except Exception as exc:  # noqa: BLE001 - text enrichment must not drop revisions
            log_failure(_LOG, f"revision-text fetch failed for tracked page {page.id}", exc, level=logging.WARNING, quotes_input=True)

    stored = flagged = 0
    for r in new:
        parent = r.get("parent_revid")
        parent_size = size_by_revid.get(parent)
        delta = (
            (r["size"] - parent_size)
            if (r.get("size") is not None and parent_size is not None)
            else None
        )

        diff_text = None
        if fetch_diffs and parent:
            try:
                d = client.fetch_compare(page.wiki, parent, r["revid"])
                diff_text = diff_summary(d.get("added", ""), d.get("removed", ""))
                if delta is None:
                    delta = d.get("added_bytes", 0) - d.get("removed_bytes", 0)
            except TransportStopped:
                raise  # R772(a): a transport change ends the page (rolled back by the caller), never a missing enrichment
            except Exception as exc:  # noqa: BLE001 - a missing diff must not drop the revision
                log_failure(_LOG, f"compare failed for tracked page {page.id} rev {r['revid']}", exc, level=logging.WARNING, quotes_input=True)

        ores_d = ores_g = ores_prov = None
        if ores_client:
            try:
                sc = ores_client.score(page.wiki, [r["revid"]]).get(r["revid"])
            except TransportStopped:
                raise  # R772(a): a transport change ends the page (rolled back by the caller), never a missing enrichment
            except Exception as exc:  # noqa: BLE001 - ORES is optional and MUST fail-open (it's often down/deprecated)
                log_failure(_LOG, f"ORES scoring failed for tracked page {page.id} rev {r['revid']}", exc, level=logging.WARNING, quotes_input=True)
                sc = None
            if sc:
                ores_d, ores_g, ores_prov = (
                    sc.get("damaging"),
                    sc.get("goodfaith"),
                    sc.get("provenance"),
                )

        fr = flag_revision(
            delta_bytes=delta,
            tags=r.get("tags"),
            editor_anon=r.get("editor_anon", False),
            minor=r.get("minor", False),
            ores_damaging=ores_d,
            burst_count=_burst_count(new, r),
        )
        session.add(
            WikiRevision(
                page_id=page.id,
                revid=r["revid"],
                parent_revid=parent,
                timestamp=r.get("timestamp"),
                editor=r.get("editor"),
                editor_anon=r.get("editor_anon", False),
                comment=r.get("comment"),
                size=r.get("size"),
                delta_bytes=delta,
                tags=",".join(r.get("tags") or []),
                minor=r.get("minor", False),
                bot=r.get("bot", False),
                diff=diff_text,
                full_text=texts_by_revid.get(r["revid"]),
                ores_damaging=ores_d,
                ores_goodfaith=ores_g,
                ores_provenance=ores_prov,
                flagged=fr.flagged,
                flag_reasons=fr.reasons_csv(),
            )
        )
        stored += 1
        flagged += 1 if fr.flagged else 0
        page.last_revid = max(page.last_revid or 0, r["revid"])

    # Edits landed -> refresh the LATEST full text (maintainer-ruled
    # 2026-06-12: the article shown is always the newest version; the revid it
    # corresponds to travels with it). One extra fetch per CHANGED page only;
    # a failure keeps the previous text — honest staleness, never a crash.
    if stored:
        newest = max((r["revid"] for r in new), default=None)
        if newest is not None and newest in texts_by_revid:
            page.latest_text = texts_by_revid[newest]
            page.latest_text_revid = newest
        else:
            try:
                cur = client.fetch_current_text(page.wiki, page.title)
                if cur.get("revid") and cur.get("text"):
                    page.latest_text = cur["text"]
                    page.latest_text_revid = cur["revid"]
            except TransportStopped:
                raise  # R772(a): a transport change ends the page (rolled back by the caller), never a missing enrichment
            except Exception as exc:  # noqa: BLE001 - latest-text refresh must not drop the revisions
                log_failure(_LOG, f"latest-text refresh failed for tracked page {page.id}", exc, level=logging.WARNING, quotes_input=True)

    _refuse_if_stopped(session, epoch)  # R617: revisions a Stop left without text, diff or score are not stored
    page.last_checked_at = now
    session.commit()
    return {"page": page.title, "new": stored, "flagged": flagged, "baseline": False}


def track_watched(
    session: Session, client, *, ores_client=None, limit_pages: int = 50, max_new: int = 50
) -> dict:
    """Update all watched pages. Returns an aggregated tally.

    ``skipped_offline`` (pages the kill switch refused) is present ONLY when it is non-zero. A refused page is not
    counted in ``pages`` and is not logged as a failure: airplane mode is the person's setting, and an all-zero tally
    that means "nothing was fetched" must be told apart from "nothing changed" (invariant #14e's corollary).
    """
    from src.database.query import capped

    pages = capped(
        session.query(WikiPage)
        .filter_by(watched=True)
        .order_by(WikiPage.last_checked_at.is_(None).desc(), WikiPage.last_checked_at.asc()),
        limit_pages,  # 0 = every watched page (no cap)
    ).all()
    from src.safety import transport_watch as tw

    # R772(a): ONE batch is one run, approved over the transport in force when it was asked for (the caller's run when it has one):
    # a change during it stops it at the next request, whichever session that request goes through.
    with tw.run(tw.current_run() or tw.for_launch(tw.mode_now())):
        return _track_pages(session, client, pages, ores_client=ores_client, max_new=max_new)


def _track_pages(session: Session, client, pages, *, ores_client, max_new: int) -> dict:
    from src.safety.fetcher import NetworkBlocked
    from src.safety.transport_watch import held_by_for, stop_reason_of

    total_new = total_flagged = pages_done = skipped_offline = 0
    stopped_by: str | None = None
    for page in pages:
        try:
            res = update_page(session, client, page, ores_client=ores_client, max_new=max_new)
            total_new += res["new"]
            total_flagged += res["flagged"]
            pages_done += 1
            # The living-source bridge: changed pages re-enter the corpus with
            # their newest text (keywords + When x Where x Who follow). A sync
            # failure never blocks tracking.
            if res.get("new") or res.get("baseline"):
                try:
                    from src.wiki.corpus import sync_page_to_corpus

                    sync_page_to_corpus(session, page)
                except Exception as exc:  # noqa: BLE001
                    session.rollback()
                    log_failure(_LOG, f"corpus sync failed for tracked page {page.id}", exc, level=logging.WARNING, quotes_input=True)
        except TransportStopped as exc:
            # R772(a): the transport changed during the batch. It stops here, by name: the rest of the pages are not asked over the
            # new transport, and nothing is retried. The page is clicked again to go on over the transport then in force.
            session.rollback()
            stopped_by = held_by_for(stop_reason_of(exc))
            break
        except Exception as exc:  # noqa: BLE001 - one bad page must not abort the batch
            session.rollback()
            if isinstance(exc, NetworkBlocked):
                skipped_offline += 1
                continue
            log_failure(_LOG, f"wiki tracking failed for tracked page {page.id}", exc, level=logging.WARNING, quotes_input=True)
    out: dict[str, int | str] = {"pages": pages_done, "new_revisions": total_new, "flagged": total_flagged}
    if skipped_offline:
        out["skipped_offline"] = skipped_offline
    if stopped_by is not None:
        out["stopped_by"] = stopped_by  # present ONLY when a transport change stopped the batch
    return out
