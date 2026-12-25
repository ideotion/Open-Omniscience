"""
First-run feed preflight: robots + sample verification for every NON-SOURCE
fetch target (commodity/index CSV feeds, calendar feeds), appended to a
shareable JSONL log.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Maintainer-ruled (2026-06-10): initialization must verify the bundled calendar
directory and extract robots verdicts for ALL default fetch targets — sources,
financial feeds, calendars — into a log the operator can hand back, so the
default install's lists can be optimized from real verdicts ("manage a clean
install"). Boot stays offline: like the source preflight, this runs ONCE,
immediately before the first scheduled scrape (the run that is already going
to the network), and on demand.

Politeness: feeds cluster on a handful of hosts (FRED, calendar.google.com,
worldpublicholiday.com, webcal.guru…). We check robots ONCE per distinct host
and verify a bounded SAMPLE of feeds per provider — enough to validate each
provider's URL pattern without hammering anyone. Full verification stays an
explicit operator action (the directory's Verify buttons / verify-batch).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

from src.ingest import (
    EthicalFetcher,
    RobotsUnreadable,
    _host_netloc,
    kill_switch_engaged_since,
    kill_switch_epoch,
    robots_get,
    robots_rules,
    transport_stopped,
)
from src.ingest.fetch_verdict import is_kill_switch_refusal
from src.monitoring.preflight import MODE_CHANGED_STOP
from src.monitoring.secret_scrub import log_failure, record_text
from src.paths import data_dir
from src.shared import read_jsonl_tail

_LOG = logging.getLogger(__name__)
_SAMPLE_PER_PROVIDER = 3


def _log_path() -> Path:
    return data_dir() / "feed_preflight.jsonl"


def has_run_before() -> bool:
    return _log_path().exists()


def _append(records: list[dict]) -> None:
    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def recent_results(limit: int = 1000) -> list[dict]:
    return read_jsonl_tail(_log_path(), limit)


_OFFLINE_STOP = (
    "the network kill switch (airplane mode) is engaged: the remaining hosts were not asked. Nothing was logged, so the feed preflight "
    "still runs on the next online pass"
)


def _check_host_robots(fetcher, host: str) -> dict:
    """One host's robots verdict (the same honest taxonomy as the source preflight).

    Audit finding 2026-07-17 (SSRF, CWE-918): same fix as
    ``src/monitoring/preflight.py::_check_one`` -- a raw
    ``fetcher.session.get(url, allow_redirects=True)`` bypasses
    ``EthicalFetcher``'s SSRF guard and per-hop redirect revalidation. Guard
    the initial target explicitly, then route through
    ``EthicalFetcher._guarded_redirect_get`` (the same guarded path every
    real fetch uses) instead of the raw session.
    """
    rec: dict = {
        "kind": "robots",
        "host": host,
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    epoch = kill_switch_epoch()  # this host's window (R614): a Stop pressed and cleared again inside it is a Stop
    try:
        EthicalFetcher._refuse_parser_mismatch(f"https://{host}")  # before the guard looks the host up (R622)
        fetcher._guard_target(urlparse(f"https://{host}").hostname)
        code, text = robots_get(fetcher, f"https://{host}/robots.txt")
        if code == 200:
            rp = robots_rules(text)
            rec["robots"] = (
                "allowed" if rp.can_fetch(fetcher.user_agent, f"https://{host}/") else "disallowed"
            )
            try:
                delay = rp.crawl_delay(fetcher.user_agent)
            except Exception:  # noqa: BLE001
                delay = None
            if delay:
                rec["crawl_delay_s"] = float(delay)
        elif code in (404, 410):
            rec["robots"] = "missing"  # no robots.txt => everything allowed (standard)
        elif code in (401, 403):
            rec["robots"] = "blocked"
        else:
            rec["robots"] = f"http_{code}"
    except RobotsUnreadable as exc:
        rec["robots"] = "unreadable"
        rec["error"] = record_text(exc, limit=200, typed=False)
    except Exception as exc:  # noqa: BLE001 - one host must not stop the sweep
        if is_kill_switch_refusal(record_text(exc)) or kill_switch_engaged_since(epoch):  # our sentence on the WHOLE scrubbed text (R298), or a Stop in the window (R614)
            # Never asked: not "unreachable". The sweep stops on it and logs nothing (run_feed_preflight).
            rec["robots"] = "skipped_offline"
            rec["skipped_offline"] = True
            rec["error"] = record_text(exc, limit=200, typed=False)
            return rec
        rec["robots"] = "unreachable"
        rec["error"] = record_text(exc, limit=200, typed=False)
    return rec


def _host_of(url: str) -> str:
    """A target's ``host``: the fetcher's host key of its URL (R628), so the report and the robots read name the host and port
    with no userinfo, in the one spelling the fetcher uses for that host (R621: lower-cased, the scheme's default port gone).
    Before, it was the URL's whole netloc, so a feed URL written with a user name and password put them in the report's host
    field and sent them with the robots read. Raises what ``urlparse`` raises, as before."""
    parts = urlparse(url)
    return _host_netloc(parts.netloc, parts.scheme) if parts.netloc else ""


def _feed_targets() -> tuple[list[dict], list[dict]]:
    """(market_feeds, calendar_feeds) as {kind, key, url, host} — from the
    bundled catalogs only; nothing is invented."""
    market = []
    try:
        from src.markets.feed_catalog import load_feeds, load_index_feeds

        for f in list(load_feeds()) + list(load_index_feeds()):
            market.append(
                {
                    "kind": "market_feed",
                    "key": f.key,
                    "url": f.url,
                    "host": _host_of(f.url),
                }
            )
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "market feed catalog unavailable for preflight", exc, level=logging.WARNING)
    calendar = []
    try:
        from src.events.feeds import load_families

        for fam in load_families():
            for fd in fam["feeds"]:
                calendar.append(
                    {
                        "kind": "calendar_feed",
                        "key": fd["id"],
                        "url": fd["url"],
                        "host": _host_of(fd["url"]),
                    }
                )
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "calendar catalog unavailable for preflight", exc, level=logging.WARNING)
    return market, calendar


def run_feed_preflight(
    fetcher,
    *,
    sample_per_provider: int = _SAMPLE_PER_PROVIDER,
    progress: Callable[[int, int, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Robots per distinct host + a per-provider sample verification; JSONL appended.

    Returns an honest summary {hosts, robots_denied, calendar_checked, market_checked}.
    Every verdict (good or bad) lands in the log — the point IS the log.

    ``progress(done, total, host)`` and ``should_stop()`` mirror
    :func:`src.monitoring.preflight.preflight_sources` so the first-run job can name
    the host it is on and stop between checks (PRH-23). A stopped run writes NO log
    and reports ``complete: False`` — this log is what :func:`has_run_before` reads,
    so a partial one would mark the feeds "done" with most of them never checked.

    Airplane mode is a stop too, and is named: a host the kill switch refused was never asked, so it is not "unreachable", and a log
    of refusals would mark the feeds "done" (``complete: False`` with ``skipped_offline``, present only then; the same idiom as the
    source preflight and the feed verification).
    """
    market, calendar = _feed_targets()
    records: list[dict] = []

    hosts = sorted({t["host"] for t in market + calendar if t["host"]})
    # done/total spans the robots pass plus both sample passes; the totals for those are
    # not known until the robots verdicts are in, so the bar is over hosts and the two
    # sample phases say so in `detail` rather than inventing a denominator.
    robots_by_host: dict[str, dict] = {}
    for i, host in enumerate(hosts):
        if should_stop is not None and should_stop():
            return {
                "hosts": len(hosts),
                "complete": False,
                "stopped": "cancelled during the robots pass; nothing was logged, so "
                "the next pass retries the whole set",
            }
        rec = _check_host_robots(fetcher, host)
        if rec.get("skipped_offline"):
            return {
                "hosts": len(hosts),
                "complete": False,
                "skipped_offline": len(hosts) - i,
                "stopped": MODE_CHANGED_STOP if transport_stopped(fetcher) else _OFFLINE_STOP,
            }
        robots_by_host[host] = rec
        records.append(rec)
        if progress is not None:
            progress(i + 1, len(hosts), host)

    def _sample(targets: list[dict]) -> list[dict]:
        by_host: dict[str, int] = {}
        picked = []
        for t in targets:
            if robots_by_host.get(t["host"], {}).get("robots") in ("disallowed", "blocked"):
                continue  # never sample where robots said no — the verdict suffices
            if by_host.get(t["host"], 0) >= sample_per_provider:
                continue
            by_host[t["host"]] = by_host.get(t["host"], 0) + 1
            picked.append(t)
        return picked

    calendar_picked, market_picked = _sample(calendar), _sample(market)
    calendar_checked = 0
    if progress is not None:
        progress(len(hosts), len(hosts), "sampling calendar feeds")
    for i, t in enumerate(calendar_picked):
        if should_stop is not None and should_stop():
            return {
                "hosts": len(hosts),
                "complete": False,
                "stopped": "cancelled while sampling calendar feeds; nothing was logged",
            }
        try:
            from src.events.feeds import verify_feed

            feed_epoch = kill_switch_epoch()  # this feed's window (R614)
            verdict = verify_feed(fetcher, t["key"])
            if verdict.get("status") == "skipped_offline" or (verdict.get("status") == "unreachable" and kill_switch_engaged_since(feed_epoch)):
                return {
                    "hosts": len(hosts),
                    "complete": False,
                    "skipped_offline": len(calendar_picked) - i + len(market_picked),  # every sampled feed from here on
                    "stopped": MODE_CHANGED_STOP if transport_stopped(fetcher) else _OFFLINE_STOP,
                }
            records.append({**t, **verdict})
            calendar_checked += 1
        except Exception as exc:  # noqa: BLE001
            records.append({**t, "status": "error", "error": record_text(exc, limit=200, typed=False)})

    market_checked = 0
    if progress is not None:
        progress(len(hosts), len(hosts), "sampling market feeds")
    for i, t in enumerate(market_picked):
        if should_stop is not None and should_stop():
            return {
                "hosts": len(hosts),
                "complete": False,
                "stopped": "cancelled while sampling market feeds; nothing was logged",
            }
        rec = {**t, "checked_at": datetime.now(UTC).isoformat(timespec="seconds")}
        feed_epoch = kill_switch_epoch()  # this feed's window (R614)
        try:
            result = fetcher.fetch(t["url"], require_html=False)
            body = result.content or ""
            rec["status"] = "ok" if body.strip() else "empty"
            rec["bytes"] = len(body.encode("utf-8", "ignore"))
        except Exception as exc:  # noqa: BLE001
            if is_kill_switch_refusal(record_text(exc)) or kill_switch_engaged_since(feed_epoch):  # our sentence on the WHOLE scrubbed text (R298), or a Stop in the window (R614)
                return {
                    "hosts": len(hosts),
                    "complete": False,
                    "skipped_offline": len(market_picked) - i,
                    "stopped": MODE_CHANGED_STOP if transport_stopped(fetcher) else _OFFLINE_STOP,
                }
            rec["status"] = "unreachable"
            rec["error"] = record_text(exc, limit=200, typed=False)
        records.append(rec)
        market_checked += 1

    _append(records)
    denied = sum(1 for r in robots_by_host.values() if r["robots"] in ("disallowed", "blocked"))
    summary = {
        "hosts": len(hosts),
        "complete": True,
        "robots_denied": denied,
        "calendar_feeds_sampled": calendar_checked,
        "market_feeds_sampled": market_checked,
        "log": str(_log_path()),
    }
    _LOG.info("feed preflight: %s", summary)
    return summary
