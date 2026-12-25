"""
The owner-only evidence archive.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Design record §9 ("two exits, one record") and §18 (privacy of the exported
artifact). The edition JSON rides the encrypted backup free; THIS is the other
exit — every article the edition's numbers were computed over, with full
metadata, written as a plain ZIP for archival and quality assurance.

Three things about it are load-bearing and are stated in the archive itself, not
only here:

* **It is PLAINTEXT leaving an encrypted store.** The corpus is encrypted at
  rest; this archive is not. Writing one is a deliberate act with a real
  consequence, so it is disclosed at the plan step, in the README, and in the
  manifest — never assumed because the operator clicked a button.
* **It is OWNER-ONLY.** It is not the published document and must not be
  distributed: it carries the corpus, not a summary of it.
* **Its article set is the period's, EXACTLY.** Not a sample, not the top N.
  The point of an evidence archive is that someone can recompute the edition's
  numbers from it; a sampled archive cannot do that, and would quietly turn the
  edition's exact counts into unverifiable ones.

The plan step exists because that last property has a price: a period's articles
can be large. The operator sees the real count and the real byte estimate before
anything is written, and decides.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func

from src.analytics.quarantine_scope import not_counted
from src.backup.attribution import (
    attribution_dicts,
    card_signals_from_edition,
    signals_from_sources,
)
from src.briefing.card import earlier_method_notes
from src.bulletin.period import Period
from src.catalog.countries import country_payload
from src.database.models import Article, Source
from src.monitoring.secret_scrub import log_failure, record_text
from src.utils.article_hash import article_hash_note
from src.utils.publish_day import shown_moment

_LOG = logging.getLogger(__name__)

_CLOCK = func.coalesce(Article.published_at, Article.created_at)

#: Articles are read and written one at a time; this only bounds how many ids are
#: resolved per round trip, never how many are exported.
_PAGE = 200

DISCLOSURE = (
    "PLAINTEXT. Your corpus is encrypted at rest; this archive is not. It contains "
    "the full text and metadata of every article this edition's numbers were computed "
    "over. It is for YOUR archive and quality assurance — it is not the published "
    "document and is not meant to be shared. Store it where you would store the "
    "corpus itself."
)


def _in_period(period: Period):
    """The ONE window filter: non-quarantined, on the coalesce(published, created) clock.

    Both the article scan and the contributing-source scan select over it. They have to
    agree — a report and its own evidence annex disagreeing about which sources
    contributed would be a defect nothing else could catch — and two copies of a filter
    are two things that can drift apart.
    """
    lo = datetime.combine(period.start, datetime.min.time())
    hi = datetime.combine(period.end, datetime.min.time())
    return and_(lo <= _CLOCK, _CLOCK < hi, not_counted(Article.id))


def _period_article_ids(session, period: Period) -> list[int]:
    """Every non-quarantined article in the period, in a stable order.

    Ids only — the ids are small, and holding the full rows for a large period is
    exactly the whole-set materialisation this file exists to avoid.
    """
    rows = (
        session.query(Article.id)
        .filter(_in_period(period))
        .order_by(Article.id)
        .all()
    )
    return [int(r[0]) for r in rows]


def period_source_rows(session, period: Period) -> list[dict]:
    """The DISTINCT sources that contributed a non-quarantined article in the period.

    Two small columns over a join, distinct — never the article rows themselves, which
    is the whole-set materialisation this module avoids everywhere else. Shared with the
    bulletin so the report and its evidence archive measure "what contributed" the same
    way; two definitions of that set is how a report and its own annex come to disagree
    about which licences apply to them.
    """
    rows = (
        session.query(Source.source_type, Source.domain)
        .join(Article, Article.source_id == Source.id)
        .filter(_in_period(period))
        .distinct()
        .all()
    )
    return [{"source_type": st, "domain": dom} for st, dom in rows]


def evidence_plan(session, period: Period, *, dest: str | os.PathLike | None = None) -> dict:
    """What an evidence archive for this period would contain, before writing it.

    The article count is EXACT. The byte figure is an ESTIMATE and says so: it is
    the stored content length summed, which is neither the compressed size on disk
    nor the compressed size in the ZIP. An estimate labelled as one is useful; an
    estimate presented as a size is a number that will be wrong.
    """
    ids = _period_article_ids(session, period)
    # Sample the first page rather than summing the whole period: the estimate is
    # labelled an estimate, so paying a full content scan to sharpen it would cost
    # a decrypt of everything to improve a number that is approximate either way.
    sample = ids[:_PAGE]
    try:
        content_bytes = int(
            session.query(func.sum(func.length(Article.content)))
            .filter(Article.id.in_(sample))
            .scalar()
            or 0
        )
        sampled = len(sample)
        estimate = int(content_bytes / sampled * len(ids)) if sampled else 0
    except Exception as exc:  # noqa: BLE001 - an estimate that cannot be made is stated as unknown
        log_failure(_LOG, "bulletin: evidence size estimate failed", exc, level=logging.WARNING)
        estimate, sampled = 0, 0

    # THE §18 ENUMERATION RIDES THE PLAN. The plan step exists so the operator
    # decides with the real numbers in front of them; what a recipient could read
    # off the file is one of those numbers, and stating it only afterwards would be
    # stating it after the decision.
    try:
        from src.bulletin.privacy import export_privacy

        privacy = export_privacy(session, {}, kind="evidence", article_ids=ids)
    except Exception as exc:  # noqa: BLE001 - a failed enumeration is stated, never silent
        log_failure(_LOG, "bulletin: export privacy enumeration failed", exc, level=logging.WARNING)
        privacy = {
            "kind": "evidence",
            "error": type(exc).__name__,
            "caveat": (
                "The list of what a reader of this archive could see could not be "
                "computed. That is an unanswered question, not an all-clear."
            ),
        }

    out: dict[str, Any] = {
        "articles": len(ids),
        "privacy": privacy,
        "estimated_bytes": estimate or None,
        "estimate_basis": (
            f"mean stored content length over the first {sampled} articles, times the "
            "exact article count; the archive is compressed, so the file will be smaller"
        )
        if sampled
        else "not measurable — the size is unknown, not zero",
        "period": period.to_dict(),
        "disclosure": DISCLOSURE,
    }
    if dest is not None:
        d = Path(dest)
        try:
            out["destination"] = str(d)
            out["destination_writable"] = d.is_dir() and os.access(d, os.W_OK)
            out["free_bytes"] = shutil.disk_usage(d).free if d.is_dir() else None
        except OSError as exc:
            out["destination_writable"] = False
            # The operator chose this path and is told why it fails (the route answers them; no record keeps it): the OS words, scrubbed.
            out["destination_error"] = record_text(exc, limit=300, typed=True)
    return out


def _toc(edition: dict) -> str:
    """A table of contents for the archive (§11 ruling 11).

    Built from what the edition actually contains — a fixed list would drift the
    moment a section is added or one of them skips.
    """
    lines = ["## Contents", "", "| file | what it is |", "|---|---|"]
    lines.append("| `edition.json` | the edition record these numbers come from |")
    lines.append("| `manifest.json` | every file in this archive with its SHA-256 |")
    lines.append(
        "| `WHAT-A-READER-CAN-SEE.md` | the §18 enumeration: what a recipient of "
        "this file could read off it |"
    )
    lines.append("| `sources.json` | every source that contributed during the period |")
    lines.append("| `articles/<id>.json` | one file per article, full text and metadata |")
    lines.append("")
    lines.append("## Sections in this edition")
    lines.append("")
    for s in edition.get("sections") or []:
        key = s.get("section", "?")
        if s.get("error"):
            lines.append(f"- **{key}** — failed to build: `{s['error']}`")
        elif s.get("skipped"):
            lines.append(f"- **{key}** — skipped: {s['skipped']}")
        else:
            w = s.get("window") or {}
            lines.append(f"- **{key}** — window {w.get('days', '?')} days")
    return "\n".join(lines)


def _earlier_method_lines(edition: dict) -> list[str]:
    """For a saved edition with cards of the earlier near-identical method: which kinds, and what that means. ``edition.json``
    itself is kept as it was saved."""
    said: dict[str, None] = {}
    kinds: list[str] = []
    for section in edition.get("sections") or []:
        types = section.get("types") if isinstance(section, dict) else None
        for entry in types if isinstance(types, list) else []:
            cards = entry.get("cards") if isinstance(entry, dict) else None
            notes = [n for card in (cards if isinstance(cards, list) else []) for n in earlier_method_notes(entry.get("type"), card)]
            if notes:
                kinds.append(str(entry["type"]).replace("_", " "))
                said.update(dict.fromkeys(notes))
    if not kinds:
        return []
    return [f"> These cards in the edition cannot be recomputed as they stand: {', '.join(kinds)}. {' '.join(said)}", ""]


def _readme(edition: dict, period: Period, article_count: int) -> str:
    m = edition.get("masthead") or {}
    return "\n".join(
        [
            f"# Bulletin evidence archive — {period.start} to {period.last_day}",
            "",
            f"> **{DISCLOSURE}**",
            "",
            "This archive holds the articles this edition's numbers were computed over —",
            "**all of them**, not a sample. That is the point: the counts in the edition can",
            "be recomputed from what is here. A sampled archive could not do that.",
            "",
            *_earlier_method_lines(edition),
            f"- Period: `{period.start}` to `{period.end}` (end exclusive), {period.days} days",
            f"- Cadence: {period.cadence}",
            f"- Articles: {article_count:,}",
            f"- Sources that contributed: {m.get('sources_contributing', '—')}",
            f"- Generated: {datetime.now(UTC).isoformat()}",
            "",
            "Quarantined articles are excluded here exactly as they are excluded from the",
            "edition; the edition's disclosures state how many there were.",
            "",
            _toc(edition),
        ]
    )


def _attribution_markdown(lines: list[dict]) -> str:
    """``ATTRIBUTION.md`` for the evidence archive.

    An EMPTY list still writes the file, because "no third-party licence applies to what
    is in here" is a finding a reader needs, and a missing file reads as a step that was
    forgotten. What it must never do is name a licence for content the archive does not
    hold.
    """
    out = [
        "# Attribution",
        "",
        "These are the licence lines that apply to the material in this archive, and",
        "only those — each is listed with the measured reason it applies.",
        "",
    ]
    if not lines:
        out += [
            "No third-party licence line applies to the sources that contributed to this",
            "archive. That is a statement about these contents, not a grant: the articles",
            "themselves remain the property of their publishers, and this archive is a",
            "research record rather than a redistribution licence.",
            "",
        ]
    else:
        for line in lines:
            out += [f"- {line['text']}", f"  - applies because: `{line['because']}`"]
        out.append("")
    return "\n".join(out)


def _open_private_new(tmp: Path) -> int:
    """Create the archive's temp file for writing: owner-only (0600) from the first byte, never through a link.

    The archive is the period's articles in PLAIN TEXT, and the corpus it copies is 0600; a plain ``open``
    made it 0644 under the usual umask, followed a symlink, and wrote into a file someone else had already
    created under the predictable temp name (in a shared folder that hands them the corpus). ``O_EXCL`` and
    ``O_NOFOLLOW`` refuse both. A leftover temp file from our own earlier, interrupted build is a regular
    file we own, and only that is removed; anything else in the way is refused, never written through.
    """
    try:
        st = os.lstat(tmp)
    except FileNotFoundError:
        st = None
    if st is not None:
        ours = not hasattr(os, "getuid") or st.st_uid == os.getuid()
        if stat.S_ISREG(st.st_mode) and ours:
            tmp.unlink()
        else:
            raise ValueError(f"something that is not this app's own leftover file is in the way: {tmp}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.open(tmp, flags, 0o600)


def build_evidence_archive(
    session,
    edition: dict,
    period: Period,
    dest: str | os.PathLike,
    *,
    should_stop=None,
    progress_cb=None,
) -> dict:
    """Write the evidence archive for one edition. Returns a report.

    Streams: one article is read, serialised and written at a time, so peak memory
    is one article rather than a period of them. The ZIP is built under a temp name
    and moved into place only when complete — a half-written archive must never be
    mistaken for a finished one.

    ``should_stop`` is honoured between articles; a cancelled build removes its
    partial file rather than leaving something that looks like an archive.
    """
    d = Path(dest)
    if not d.is_dir():
        raise ValueError(f"destination is not a directory: {d}")

    ids = _period_article_ids(session, period)
    name = f"{period.last_day.strftime('%Y%m%d')}-OOS-{period.cadence}-evidence.zip"
    final = d / name
    tmp = d / (name + ".oopart")

    members: list[dict] = []
    written = 0
    cancelled = False

    def _add(zf: zipfile.ZipFile, arcname: str, text: str) -> None:
        data = text.encode("utf-8")
        zf.writestr(arcname, data)
        members.append(
            {
                "name": arcname,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )

    fd = _open_private_new(tmp)
    try:
        with os.fdopen(fd, "wb") as fh, zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
            _add(zf, "README.md", _readme(edition, period, len(ids)))
            # A JSON FILE is not a response, so it does not pass the app's country boundary by itself: through it
            # explicitly, or a published record reads `fr` in the archive and `FRA` over the API (S05-02 S2).
            from src.api.country_wire import to_wire

            _add(zf, "edition.json", json.dumps(to_wire(edition), indent=2, default=str))
            # The enumeration travels INSIDE the archive too: the person who opens
            # this file months from now is not always the one who exported it, and
            # by then the panel that stated this is somewhere else entirely.
            try:
                from src.bulletin.privacy import export_privacy, privacy_markdown

                _add(
                    zf,
                    "WHAT-A-READER-CAN-SEE.md",
                    privacy_markdown(
                        export_privacy(session, edition, kind="evidence", article_ids=ids)
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - never lose the archive to its own note
                log_failure(_LOG, "bulletin: could not write the privacy note", exc, level=logging.WARNING)
                _add(
                    zf,
                    "WHAT-A-READER-CAN-SEE.md",
                    "# What a reader of this file can see\n\n"
                    f"This list could not be computed ({type(exc).__name__}).\n"
                    "That is an unanswered question, not an all-clear.\n",
                )

            srcs = {
                int(sid): {
                    "id": int(sid),
                    "name": nm,
                    "domain": dom,
                    "country": ctry,
                    "source_type": st,
                }
                for sid, nm, dom, ctry, st in session.query(
                    Source.id, Source.name, Source.domain, Source.country, Source.source_type
                )
            }

            contributed: set[int] = set()
            for i in range(0, len(ids), _PAGE):
                if should_stop is not None and should_stop():
                    cancelled = True
                    break
                chunk = ids[i : i + _PAGE]
                for art in session.query(Article).filter(Article.id.in_(chunk)):
                    contributed.add(int(art.source_id))
                    _add(
                        zf,
                        f"articles/{art.id}.json",
                        json.dumps(
                            {
                                "id": int(art.id),
                                "title": art.title,
                                "url": art.url,
                                "canonical_url": art.canonical_url,
                                "source_id": int(art.source_id),
                                "source": srcs.get(int(art.source_id), {}).get("domain"),
                                "published_at": shown_moment(art.published_at),
                                "created_at": str(art.created_at) if art.created_at else None,
                                "language": art.language,
                                "detected_language": art.detected_language,
                                "country": country_payload(art.country),
                                "author": art.author,
                                "word_count": art.word_count,
                                "hash": art.hash,
                                **({"hash_note": note} if (note := article_hash_note(art)) else {}),
                                "content": art.get_content(),
                            },
                            indent=2,
                            default=str,
                        ),
                    )
                    written += 1
                if progress_cb is not None:
                    try:
                        progress_cb(written, len(ids))
                    except Exception:  # noqa: BLE001 - progress never breaks the build
                        pass

            _add(
                zf,
                "sources.json",
                json.dumps(
                    to_wire([srcs[s] for s in sorted(contributed) if s in srcs]), indent=2, default=str
                ),
            )
            # THE LICENCE LINES THAT APPLY (Q1008 = a), measured against the sources that
            # actually CONTRIBUTED to this archive rather than against the corpus. A
            # CC BY-SA line on a ZIP holding no Wikipedia text is not caution, it is a
            # false statement about the contents — and it teaches a reader to skip the
            # block. Written as its own member so the person who opens this file years
            # from now finds the terms beside the articles, not in a panel that is long
            # gone; also carried in the manifest so a tool can read it.
            # PLUS the lane cards the edition it carries SHOWS: ``edition.json`` holds the whole
            # edition, cards section included, so a credit computed from sources alone would
            # sit beside an OpenStreetMap card and say no third-party line applies.
            attribution = attribution_dicts(
                signals_from_sources(srcs[s] for s in sorted(contributed) if s in srcs)
                | card_signals_from_edition(edition)
            )
            _add(zf, "ATTRIBUTION.md", _attribution_markdown(attribution))
            # The manifest describes every member EXCEPT itself — a file cannot
            # carry its own hash. Said plainly rather than left to be noticed.
            zf.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "schema": "oo-bulletin-evidence-1",
                        "generated_at": datetime.now(UTC).isoformat(),
                        "period": period.to_dict(),
                        "articles": written,
                        "articles_expected": len(ids),
                        "complete": not cancelled,
                        "disclosure": DISCLOSURE,
                        "attribution": attribution,
                        "note": (
                            "manifest.json is not listed in its own members — a file "
                            "cannot contain its own hash"
                        ),
                        "members": members,
                    },
                    indent=2,
                    default=str,
                ),
            )
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    if cancelled:
        tmp.unlink(missing_ok=True)
        return {
            "cancelled": True,
            "articles_written": written,
            "articles_expected": len(ids),
            "note": "the partial archive was removed — it must never look like a finished one",
        }

    try:
        os.replace(tmp, final)
    except BaseException:
        # A complete plaintext archive under a temp name is still the corpus in clear text.
        tmp.unlink(missing_ok=True)
        raise
    return {
        "path": str(final),
        "filename": name,
        "attribution": attribution,
        "articles": written,
        "articles_expected": len(ids),
        "complete": written == len(ids),
        "bytes": final.stat().st_size,
        "disclosure": DISCLOSURE,
        "method": (
            "every non-quarantined article in the period on the "
            "coalesce(published_at, created_at) clock, streamed one at a time"
        ),
    }
