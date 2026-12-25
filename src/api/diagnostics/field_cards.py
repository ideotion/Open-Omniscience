"""Every Home card and what it was built from, as ONE zip (saved by the Field data button).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Maintainer-asked 2026-11-14 (Lane X): «include in the field test to download all cards and their
full associated content, so I can hand it back to you for analysis and optimization».
``FIELD_DATA_EXPORTS`` in ``src/static/app-diagnostics.js`` POSTs this route; delete it only
together with that entry. Imported after the other field-data route, so no pinned position moves.

WHAT THE ZIP HOLDS
------------------
* ``manifest.json``: what each file is, and in plain words what PERSONAL content the zip carries
  (article titles and excerpts, date snippets, entities, links, the terms the cards are about,
  places with and without coordinates), counted from the files themselves rather than asserted,
  and what the app cannot detect (another service's credential written into text).
* ``feed.json``: the Home feed exactly as the app serves it from its cache (the same cards the
  full view and the simple view show), each with its dismissed state, plus the feed's own record:
  when it was computed, whether the last refresh stopped early or kept the previous feed, which
  producers were stopped at their bound, each producer's time and outcome, and whether the corpus
  has grown enough since for the app to call the feed stale. Nothing is recomputed: a field file
  describes what the operator saw.
* ``cards.json``: per card, the app's own checks (the trigger math recomputed, the
  non-fabrication checks, whether its article ids resolve) and its evidence: the articles behind
  it (exact count, a bounded sample with metadata, linked layers and an excerpt), and the keyword
  facts when the card is about a term.
* ``quality.json``: ``src.briefing.card_quality`` run over all of it, the same checks
  ``scripts/card_quality_report.py`` runs on the returned file.
* ``selfcheck.jsonl``: the recurring self-check history (one line per Home refresh, newest 200).

WHAT STAYS HOME. Every string passes ``scrubbed_value`` (no passphrase the process holds, in any
shape). Every web address in every string, under any key, loses its user name, password, query and
fragment (a token in a query string is the secret an address most often carries); other schemes keep
only their scheme. A newsletter's body, and every layer read out of it, stays out unless
``OO_QUALITY_INCLUDE_NEWSLETTER_TEXT`` is set, the R655 gate the other field files use.
Read-only, loopback, no network; a POST (R694) because it reads article text.
"""

from __future__ import annotations

import io
import json
import re
import threading
import time
import zipfile
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session

from src.analytics.split_gate import covers as _library_covers
from src.database.session import get_db

from ._base import router

FIELD_CARDS_SCHEMA = "oo-field-cards-1"
#: Articles with a payload per card (the exact total is always stated beside it).
FIELD_CARDS_MAX_ARTICLES = 25
#: Characters of article text per shown article.
FIELD_CARDS_EXCERPT_CHARS = 600
#: Linked rows (keywords, places, entities, ...) per layer per shown article.
FIELD_CARDS_MAX_LINKED_ROWS = 10
#: Seconds spent resolving evidence before the remaining cards are written without it (and say so).
FIELD_CARDS_EVIDENCE_BUDGET_S = 180.0
_STATEMENT_DEADLINE_S = 240.0


#: An absolute address inside a string: a web or file address (``scheme://``) or one of the schemes whose body
#: is an address, a payload or code. A word followed by a colon ("note:x", "sha256:ab") is not one.
_ADDRESS = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+]{1,31}://|(?<![\w/:])//(?=[^\s/])|\b(?:mailto|data|javascript|vbscript|tel|sms):|\bwww\.)"
    r"[^\s\"'<>]+"
)


def _clean_url(url: str) -> str:
    """An address as this file may carry it.

    ``http``/``https`` (and a scheme-less ``//host`` or ``www.host``) keep host, port and path, never
    user name, password, query or fragment (a per-subscriber token in a query is the secret an address
    most often carries, and a newsletter's link sanitizer removes only the parameters it knows). Every
    other scheme (``mailto:``, ``data:``, ``javascript:``, ``postgres://``, ``ssh://``, ...) keeps only its
    scheme: its body is an address, credentials, a payload or code, never something a card check needs.
    A relative path ("/#markets") is the app's own and is kept."""
    probe = url
    if url.startswith("//"):
        probe = "http:" + url
    elif url[:4].lower() == "www.":
        probe = "http://" + url
    try:
        parts = urlsplit(probe)
    except ValueError:
        return "[address withheld]"
    scheme = (parts.scheme or "").lower()
    if not scheme:
        return url
    if scheme in ("http", "https") and parts.netloc:
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"  # an IPv6 literal keeps its brackets, or the port would be unreadable
        try:
            if parts.port:
                host = f"{host}:{parts.port}"
        except ValueError:
            pass
        cleaned = urlunsplit((scheme, host, parts.path, "", ""))
        if probe is not url:  # give it back in the form it came in
            cleaned = cleaned.removeprefix("http:") if url.startswith("//") else cleaned.removeprefix("http://")
        return cleaned
    return f"{scheme}:[withheld]"


def _clean_text(text: str) -> str:
    """``text`` with every absolute address in it cleaned by :func:`_clean_url`, wherever it sits."""
    if ":" not in text and "//" not in text and "www." not in text.lower():
        return text
    return _ADDRESS.sub(lambda m: _clean_url(m.group(0)), text)


def _clean_urls(value: Any) -> Any:
    """Every string in ``value`` (any key, any depth, lists of strings too) with its addresses cleaned."""
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, dict):
        return {k: _clean_urls(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean_urls(v) for v in value]
    return value


def _layer_items(doc: dict, layer: str) -> list[dict]:
    """Every row of one linked layer across the cards file's shown articles (each article once)."""
    out: list[dict] = []
    for it in _shown_articles(doc).values():
        block = (it.get("linked") or {}).get(layer) or {}
        out.extend(x for x in block.get("items") or [] if isinstance(x, dict))
    return out


def _shown_articles(doc: dict) -> dict:
    """The shown articles by id (an article behind several cards counts once)."""
    out: dict = {}
    for r in doc.get("cards") or []:
        for it in ((r.get("evidence") or {}).get("articles") or {}).get("items") or []:
            if isinstance(it, dict) and it.get("id") is not None:
                out.setdefault(it["id"], it)
    return out


def _newsletter_article_ids(db: Session, ids: list[int]) -> set[int]:
    """Which of ``ids`` are newsletters, by the R655 test the other field files use."""
    from sqlalchemy import or_, select

    from src.database.models import Article, Source
    from src.ingest.email import NEWSLETTER_SOURCE_DOMAINS

    out: set[int] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows = db.execute(
            select(Article.id)
            .outerjoin(Source, Source.id == Article.source_id)
            .where(Article.id.in_(chunk))
            .where(or_(Source.domain.in_(NEWSLETTER_SOURCE_DOMAINS), Article.newsletter_attached_via.isnot(None)))
        ).all()
        out.update(int(r[0]) for r in rows)
    return out


def _evidence_ids(card: dict) -> list[int]:
    ids = [i for i in card.get("article_ids") or [] if isinstance(i, int)]
    seen = set(ids)
    for e in card.get("evidence") or []:
        if isinstance(e, dict):
            for name in ("article_id", "id"):
                v = e.get(name)
                if isinstance(v, int) and not isinstance(v, bool):
                    if v not in seen:
                        ids.append(v)
                        seen.add(v)
                    break
    return ids


def _card_evidence(db: Session, card: dict, *, include_newsletters: bool) -> dict:
    from src.briefing.card_audit import _keyword_facts, _resolve_articles, _safe_section

    ids = _evidence_ids(card)
    shown = ids[:FIELD_CARDS_MAX_ARTICLES]
    resolved = _safe_section(
        "articles",
        lambda: _resolve_articles(
            db, ids, depth="standard", excerpt_chars=FIELD_CARDS_EXCERPT_CHARS,
            max_linked_rows=FIELD_CARDS_MAX_LINKED_ROWS, shown_ids=shown,
        ),
    )
    withheld = 0
    if isinstance(resolved, dict) and resolved.get("items") and not include_newsletters:
        letters = _newsletter_article_ids(db, [it["id"] for it in resolved["items"] if isinstance(it.get("id"), int)])
        for it in resolved["items"]:
            if it.get("id") in letters:
                # The body AND everything read out of it: date snippets, link targets and texts, entities,
                # keyword terms, places, AI keywords. The title goes with it when the file is written (row 1370).
                note = "a newsletter body stays home unless OO_QUALITY_INCLUDE_NEWSLETTER_TEXT is set (R655)"
                it["content"] = {"withheld": note}
                if "linked" in it:
                    it["linked"] = {"withheld": note + "; so do the layers read out of it"}
                withheld += 1
    keywords = _safe_section("keywords", lambda: _keyword_facts(db, SimpleNamespace(key=card.get("key") or "")))
    return {
        "total": len(ids),
        "from_article_ids": len(card.get("article_ids") or []),
        "shown": resolved.get("shown") if isinstance(resolved, dict) else 0,
        "resolved_total": resolved.get("resolved_total") if isinstance(resolved, dict) else None,
        "missing_n": resolved.get("missing_n") if isinstance(resolved, dict) else None,
        "quarantined_n": resolved.get("quarantined_n") if isinstance(resolved, dict) else None,
        "newsletter_bodies_withheld": withheld,
        "articles": resolved,
        "keywords": keywords,
        "note": "'total' is the exact number of articles behind the card; 'shown' is how many carry a payload here.",
    }


def build_field_cards_files(db: Session, *, now: datetime | None = None) -> dict[str, str]:
    """The zip's files, by name. Reads the cache and the evidence; writes nothing."""
    from src.api.diagnostics.source_samples import include_newsletter_text
    from src.api.shared_file_route import masked_text
    from src.briefing import service
    from src.briefing.card_audit import check_trigger, non_fabrication_checks
    from src.briefing.card_quality import CHECKS, quality_report, with_producers
    from src.briefing.registry import producers
    from src.briefing.typed_text import FILES_STILL_NAME, without_typed_text
    from src.monitoring.secret_scrub import scrubbed_value
    from src.monitoring.shared_file_mask import SharedFileMask

    now = now or datetime.now(UTC)
    include_nl = include_newsletter_text()
    payload = service._read_cache() or {}
    has_feed = bool(payload)
    view = service._present(payload, include_dismissed=True) if has_feed else {"cards": []}
    try:
        stale = bool(service._is_cache_stale(db, payload)) if has_feed else None
    except Exception:  # noqa: BLE001 - a count that cannot be read leaves the answer unknown, not false
        stale = None
    registered = [n for n, _p in producers()]
    # Row 1234: these files are made to be sent, so a fired watch's name and query are left out here, before anything reads a card.
    cards = [without_typed_text(c) for c in with_producers(payload, [c for c in view.get("cards") or [] if isinstance(c, dict)])]
    meta_keys = ("version", "generated_at", "article_count", "incomplete_reason", "kept_reason",
                 "stopped_producers", "producer_deadline_s", "producer_timings", "card_producers")
    meta = {k: payload.get(k) for k in meta_keys if k in payload}
    feed = {
        "schema": FIELD_CARDS_SCHEMA,
        "library_covers": _library_covers(),  # R1046 (row 1082): what the cards and their evidence cover
        "feed_present": has_feed,
        "feed": meta,
        "stale_by_corpus_growth": stale,
        "registered_producers": registered,
        "count": view.get("count"),
        "total": view.get("total"),
        "dismissed_count": view.get("dismissed_count"),
        "cards": cards,
        "note": ("The cards exactly as the app's cache serves them to Home (full and simple view), dismissed ones "
                 "included and flagged. Nothing here was recomputed for this file. The name and the search text of a "
                 "watch you saved, and the keyword themes you made, are left out."),
    }

    started = time.monotonic()
    per_card: dict[str, dict] = {}
    rows = []
    skipped = 0
    from src.database.maintenance import StatementTimeout, statement_deadline

    with statement_deadline(db, _STATEMENT_DEADLINE_S):
        for c in cards:
            cid = str(c.get("id"))
            arithmetic = check_trigger(c.get("trigger"))
            if time.monotonic() - started < FIELD_CARDS_EVIDENCE_BUDGET_S:
                try:
                    evidence: dict = _card_evidence(db, c, include_newsletters=include_nl)
                except StatementTimeout:
                    skipped += 1
                    evidence = {"skipped": "statement deadline", "deadline_s": _STATEMENT_DEADLINE_S,
                                "total": len(_evidence_ids(c))}
            else:
                skipped += 1
                evidence = {"skipped": "time budget", "budget_s": FIELD_CARDS_EVIDENCE_BUDGET_S,
                            "total": len(_evidence_ids(c))}
            per_card[cid] = {"arithmetic": arithmetic}
            if "skipped" not in evidence:
                per_card[cid]["evidence"] = evidence
            rows.append({
                "card_id": cid,
                "type": c.get("type"),
                "produced_by": c.get("produced_by"),
                "dismissed": bool(c.get("dismissed")),
                "arithmetic": arithmetic,
                "non_fabrication": non_fabrication_checks(c),
                "evidence": evidence,
            })
    cards_doc = {
        "schema": FIELD_CARDS_SCHEMA,
        "cards": rows,
        "evidence_skipped_by_budget": skipped,
        "evidence_seconds": round(time.monotonic() - started, 1),
        "limits": {
            "articles_with_payload_per_card": FIELD_CARDS_MAX_ARTICLES,
            "excerpt_chars": FIELD_CARDS_EXCERPT_CHARS,
            "linked_rows_per_layer": FIELD_CARDS_MAX_LINKED_ROWS,
            "evidence_budget_s": FIELD_CARDS_EVIDENCE_BUDGET_S,
        },
    }
    quality = quality_report(cards, meta=meta, registered=registered, per_card=per_card, now=now)

    history = ""
    try:
        path = service._self_check_path()
        if path.exists():
            history = path.read_text("utf-8")
    except OSError:
        history = ""

    # Scrub FIRST, clean after: cleaning cuts and lowercases, and a cut or recased secret is one the scrub can no
    # longer find (secret_scrub: every cut comes after it). Cleaning can only remove text, never rebuild a secret.
    feed = _clean_urls(scrubbed_value(feed))
    cards_doc = _clean_urls(scrubbed_value(cards_doc))
    quality = _clean_urls(scrubbed_value(quality))
    history = scrubbed_value(history)
    # Row 1370: newsletter senders and subjects, and paths under a home folder, are left out of a file made to be sent.
    mask = SharedFileMask.of(db)
    feed, cards_doc, quality = mask.value(feed), mask.value(cards_doc), mask.value(quality)
    history = masked_text(history, "selfcheck.jsonl", mask)

    shown = _shown_articles(cards_doc)
    excerpts = sum(1 for it in shown.values() if isinstance(it.get("content"), dict) and it["content"].get("text"))
    places = _layer_items(cards_doc, "mentioned_places")
    signal_coords = sum(
        1 for c in feed["cards"] if isinstance(c.get("signal"), dict)
        and any(k in c["signal"] and c["signal"][k] is not None for k in ("lat", "lon", "latitude", "longitude"))
    )
    from src import __version__
    from src.paths import instance_tag

    manifest = {
        "schema": FIELD_CARDS_SCHEMA,
        "generated_at": now.isoformat(timespec="seconds"),
        "app_version": __version__,
        "instance": instance_tag(),   # which data folder this came from, a random tag kept in the folder (src/paths.py instance_tag)
        "files": {
            "feed.json": "the Home feed as served from the cache, every card, dismissed ones flagged, with the feed's own record",
            "cards.json": "per card: the app's own checks and the evidence it was built from",
            "quality.json": "the card quality checks over all of it (the same ones scripts/card_quality_report.py runs)",
            "selfcheck.jsonl": "the recurring self-check after each Home refresh, newest 200 (check ids, counts, card ids)",
        },
        "personal_content": {
            "summary": (
                "This file describes what you collected and follow. Read it before you send it; it leaves your "
                "machine only if you send it."
            ),
            "still_names": FILES_STILL_NAME,
            **mask.manifest(),
            "cards": len(cards),
            "card_text": "every card's title and summary, which name the terms, places, sources and stories they are about",
            "articles_shown": len(shown),
            "article_text_excerpts": excerpts,
            "excerpt_chars_max": FIELD_CARDS_EXCERPT_CHARS,
            "article_metadata": "per shown article: title, address (cleaned), source name, domain and country, dates, "
                                "language, word count, sentiment, the news server's address and fetched host",
            "mentioned_date_snippets": len(_layer_items(cards_doc, "mentioned_dates")),
            "entities_named": len(_layer_items(cards_doc, "entities")),
            "outbound_links": len(_layer_items(cards_doc, "outbound_links")),
            "keyword_terms": len(_layer_items(cards_doc, "keyword_mentions")) + len(_layer_items(cards_doc, "ai_keywords")),
            "mentioned_places": len(places),
            "mentioned_places_with_coordinates": sum(1 for p in places if p.get("lat") is not None and p.get("lon") is not None),
            "cards_with_coordinates": signal_coords,
            "newsletter_bodies": (
                "included (OO_QUALITY_INCLUDE_NEWSLETTER_TEXT is set)" if include_nl
                else "withheld, with every layer read out of them (R655)"
            ),
            "dismissed_cards": sum(1 for c in cards if c.get("dismissed")),
            "counts_note": "counts are of rows in this file; an article behind several cards is counted once",
        },
        "not_included": [
            "the passphrases this app holds: every string is scrubbed of them, in every shape",
            "query strings, fragments, user names and passwords in web addresses, wherever they appear: removed; "
            "every other kind of address (mailto:, data:, postgres://, ssh://, ...) keeps only its scheme",
            "anything from the network: nothing is fetched to make this file",
        ],
        "not_detected": [
            "other credentials (another service's token or key) written into text or into the path of an address, "
            "and an address written without any scheme, // or www.: the app does not recognise them, so read the "
            "file before you send it",
        ],
        "checks": {k: v["what"] for k, v in CHECKS.items()},
    }
    dump = json.dumps
    return {
        "manifest.json": dump(manifest, ensure_ascii=False, indent=2, default=str),
        "feed.json": dump(feed, ensure_ascii=False, indent=2, default=str),
        "cards.json": dump(cards_doc, ensure_ascii=False, indent=2, default=str),
        "quality.json": dump(quality, ensure_ascii=False, indent=2, default=str),
        "selfcheck.jsonl": history,
    }


_ONE_AT_A_TIME = threading.Lock()


@router.post("/field-cards")
def field_cards(db: Session = Depends(get_db)) -> Response:
    """Field data export: every Home card and its evidence, as ONE zip (see the module docstring).

    One build at a time: a second press while one runs gets a 429 rather than a second copy of the work."""
    if not _ONE_AT_A_TIME.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="the cards file is already being made; try again when it is done",
                            headers={"Retry-After": "5"})
    try:
        files = build_field_cards_files(db)
    finally:
        _ONE_AT_A_TIME.release()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name, data in files.items():
            z.writestr(name, data)
    from src.paths import instance_tag

    inst = instance_tag()
    fname = f"oo-field-cards-{datetime.now().strftime('%Y%m%d-%H%M')}-{inst}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "X-OO-Instance": inst},
    )


# --------------------------------------------------------------------------- #
# Sources this install qualified that no shipped catalogue has, PROPOSED for review (maintainer 2026-11-14). Saved by the
# Field data button; scripts/propose_source_additions.py reads it. Nothing is ever added to a catalogue by this.
# --------------------------------------------------------------------------- #
@router.post("/field-candidate-sources")
def field_candidate_sources(db: Session = Depends(get_db)) -> Response:
    """ONE zip: ``candidates.json`` (src/catalog/candidate_sources.py) and a ``manifest.json`` that says what it holds.
    POST (R694): it reads the whole sources table and groups the article table. Read-only, no network."""
    from src import __version__
    from src.catalog.candidate_sources import build_candidate_sources
    from src.monitoring.secret_scrub import scrubbed_value
    from src.monitoring.shared_file_mask import SharedFileMask
    from src.paths import instance_tag

    inst = instance_tag()
    mask = SharedFileMask.of(db)
    doc = mask.value(scrubbed_value(build_candidate_sources(db)))
    cands = doc.get("candidates") or []
    manifest = {
        "schema": "oo-field-candidate-sources-1",
        "generated_at": doc.get("generated_at"),
        "app_version": __version__,
        "instance": inst,
        "what_it_holds": (
            f"{len(cands)} sources this install qualified by its own measurement that no shipped catalogue has, each "
            "with its name, domain, feed address (scheme, host, port and path only), tags, language, country and the "
            "qualification evidence (attempt counts and dates, articles stored and their dates). No article text."
        ),
        "left_out": doc.get("left_out"),
        "left_out_of_every_file": mask.manifest()["left_out"],
        "newsletters_checked": mask.checked,
        "proposal": "every row is proposed: nothing is added to the shipped list without a maintainer's review and a pull request",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        z.writestr("candidates.json", json.dumps(doc, ensure_ascii=False, separators=(",", ":"), default=str))
    fname = f"oo-candidate-sources-{datetime.now().strftime('%Y%m%d-%H%M')}-{inst}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "X-OO-Instance": inst},
    )
