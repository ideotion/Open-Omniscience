"""
Monitoring API: real source health + corpus-volume anomalies.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

from collections import Counter
from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.api.ingestion import get_fetcher
from src.database.models import Source
from src.database.session import get_db
from src.ingest import EthicalFetcher, kill_switch_engaged_since, kill_switch_epoch
from src.ingest.fetch_verdict import (
    KILL_SWITCH_REFUSAL,
    is_kill_switch_refusal,
    is_transport_change_refusal,
)
from src.monitoring.anomaly import volume_anomalies
from src.monitoring.health import check_source

router = APIRouter(prefix="/api/monitoring", tags=["monitoring"])


@router.post("/health")
def sources_health(
    limit: int = Query(25, ge=1, le=200, description="Max sources to probe in one call"),
    db: Session = Depends(get_db),
    fetcher: EthicalFetcher = Depends(get_fetcher),
) -> dict:
    """Run a real reachability check against enabled sources.

    Checks run sequentially through the rate-limited fetcher, so a hard cap
    (``limit``) prevents an accidental very-long hang when the catalog is large
    (the seeded catalog has ~1,800 sources).
    """
    sources = (
        db.query(Source)
        .filter((Source.enabled.is_(True)) | (Source.enabled.is_(None)))
        .order_by(Source.priority, Source.id)
        .limit(limit)
        .all()
    )
    epoch = kill_switch_epoch()  # before the first probe (R614)
    results = [check_source(s, fetcher=fetcher).to_dict() for s in sources]
    # A probe the network kill switch refused never reached the host: counting it as "down" blames the source for the person's
    # own setting (the per-source detail already names the switch, so the count has to as well). The fetcher's own refusal is
    # written before any request, so its WHOLE sentence at the start of the detail is the switch's whatever the switch reads now (a
    # Stop cleared again before the count, R614); the whole sentence, not its head, because a detail can open with a host name
    # (a redirect's hostname keeps its spaces, so a BlockedTarget for "network kill switch is active.evil.example" starts with the
    # head) and every writer raises the full constant. The socket guard's sentence as requests wraps it is matched only when a Stop
    # touched the sweep (R298).
    stopped = kill_switch_engaged_since(epoch)

    def _refused(detail: str | None) -> bool:
        return detail is not None and (detail.startswith(KILL_SWITCH_REFUSAL) or (stopped and is_kill_switch_refusal(detail)))

    def _counted_as(status: str, detail: str | None) -> str:
        if status != "down":
            return status
        if is_transport_change_refusal(detail):
            return "refused_by_fetch_mode_change"  # row 1349: the same, for a change of the fetch mode
        return "refused_by_kill_switch" if _refused(detail) else status

    summary = Counter(_counted_as(r["status"], r.get("detail")) for r in results)
    return {"checked": len(results), "limit": limit, "summary": dict(summary), "sources": results}


@router.get("/anomalies")
def corpus_anomalies(
    z_threshold: float = Query(2.0, ge=0.5),
    db: Session = Depends(get_db),
) -> dict:
    """Flag days whose article volume deviates >= z_threshold SDs from the mean."""
    # Grouped in SQL (S9): COUNT per publish-day via an index-only scan of
    # idx_article_published_at — O(days) rows instead of materialising one published_at per
    # article (the field-scale freeze). ``substr(published_at, 1, 10)`` matches Python's
    # ``datetime.date()`` on the naive stored ISO string byte-for-byte (verified), so the
    # daily counts — and every downstream z-score — are byte-identical to the prior loop.
    daily = {
        date.fromisoformat(d): int(c)
        for d, c in db.execute(
            text(
                "SELECT substr(published_at, 1, 10) AS d, COUNT(*) AS c FROM articles"
                " WHERE published_at IS NOT NULL GROUP BY substr(published_at, 1, 10)"
            )
        )
    }
    anomalies = volume_anomalies(daily, z_threshold=z_threshold)
    from sqlalchemy import select

    from src.analytics.undated import KIND_LEFT_OUT_FIGURE, undated_in_select
    from src.database.models import Article

    return {
        "days_observed": len(daily),
        "z_threshold": z_threshold,
        "anomalies": [a.to_dict() for a in anomalies],
        # Row 459 (R853): the daily volume reads published_at alone (every article, as the counts above), so an article
        # whose page gave no date is not in it; this says how many.
        "undated": undated_in_select(db, select(Article.id), kind=KIND_LEFT_OUT_FIGURE),
    }
