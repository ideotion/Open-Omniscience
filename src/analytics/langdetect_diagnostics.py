"""How sure the language detector is on THIS store (row 560): a counts-only member of the field Diagnostics zip.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. py3langid 0.4.0 reports lower probabilities than 0.3.0 (row 552, R884), so the same 0.90 gate refuses more
articles on a new install. The measurement that showed it was made on public text; this member lets a field bundle
show the same thing on the user's own articles without a single word of them leaving the machine.

WHAT IS RECORDED. A bounded random sample of stored, unquarantined articles (at most :data:`SAMPLE_MAX` articles and
:data:`SECONDS_MAX` seconds, whichever comes first, both stated): the installed detector version and the gate; for
each language the detector put on top, how many and a histogram of its top probability in 0.05 bins (20 counts,
bin 19 is 0.95-1.00), how many fell under the gate's 0.90; and, for articles that carry a declared language, how
often the gated decision agrees, disagrees or decides nothing. The twelve most frequent top languages are listed;
the rest are summed under ``other``. Counts, codes and times only: never a text, title, URL, source name or id.

HOW. Ids are drawn at random between the store's smallest and largest id and read by primary key, so the sample
never scans the article table (a rowid scan would decrypt every page of an encrypted store). Reads only; the
session is rolled back and closed, and nothing takes the writer.
"""

from __future__ import annotations

import random
import time
from collections import Counter
from typing import Any

#: The most articles one bundle reads, and the most seconds it spends: about 1 ms to classify and a few ms to
#: decrypt an article, so 400 articles cost a second or two; the time cap protects a slow disk.
SAMPLE_MAX = 400
SECONDS_MAX = 20.0
#: Languages listed by name; the rest are summed under "other", so the member's size has a ceiling.
LANGS_SHOWN = 12
BINS = 20
DEFAULT_MAX_BYTES = 3_000


def _bin(p: float) -> int:
    return max(0, min(BINS - 1, int(p * BINS)))


def _hist_text(counts: list[int]) -> str:
    """A comma string, not a JSON list: the bundle writes members indented, and a list would take a line per bin."""
    return ",".join(str(c) for c in counts)


def _bare(code: str | None) -> str | None:
    c = (code or "").strip().lower().replace("_", "-").split("-")[0]
    return c or None


def _version() -> str:
    from importlib import metadata

    try:
        return metadata.version("py3langid")
    except Exception:  # noqa: BLE001 - absent or unreadable: named, never guessed
        return "not installed"


def _sample(session: Any, rng: random.Random, deadline: float) -> list[tuple[str | None, str]]:
    """(declared, content) for up to SAMPLE_MAX random live articles, read by id."""
    from sqlalchemy import func, or_, select

    from src.database.models import Article

    lo, hi = session.execute(select(func.min(Article.id), func.max(Article.id))).one()
    if lo is None:
        return []
    live = or_(Article.quarantined.is_(None), Article.quarantined.is_(False))
    seen: set[int] = set()
    out: list[tuple[str | None, str]] = []
    for _round in range(8):
        if len(out) >= SAMPLE_MAX or time.monotonic() > deadline:
            break
        want = SAMPLE_MAX - len(out)
        draw = {rng.randint(int(lo), int(hi)) for _ in range(want * 2)} - seen
        seen |= draw
        ids = sorted(draw)
        for i in range(0, len(ids), 500):
            rows = (
                session.execute(select(Article).where(Article.id.in_(ids[i : i + 500]), live))
                .scalars()
                .all()
            )
            for a in rows:
                if len(out) >= SAMPLE_MAX or time.monotonic() > deadline:
                    break
                content = a.get_content() if hasattr(a, "get_content") else (a.content or "")
                out.append((a.language, content or ""))
                session.expunge(a)
        if hi - lo + 1 <= len(seen):
            break
    return out


def measure(rng: random.Random | None = None) -> dict[str, Any]:
    from src.analytics import langdetect as ld

    t0 = time.monotonic()
    out: dict[str, Any] = {
        # An identifier, not a sentence (the member is data, row 206): random ids, read by primary key, classified as
        # detect_language does -- the first ``max_chars`` of a text of ``min_chars`` or more, accepted at ``min_prob``.
        "method": "random_ids_read_by_primary_key",
        "detector": {
            "py3langid": _version(),
            "min_prob": ld._MIN_PROB,
            "min_chars": ld._MIN_CHARS,
            "max_chars": ld._MAX_CHARS,
        },
        "sample_max": SAMPLE_MAX,
        "seconds_max": SECONDS_MAX,
    }
    ident = ld._get_identifier()
    if ident is None:
        out["not_measured"] = "the detector is not available in this install"
        return out
    from src.database.session import get_session

    session = get_session()
    try:
        rows = _sample(session, rng or random.Random(), t0 + SECONDS_MAX)
    finally:
        session.rollback()
        session.close()
    tops: Counter[str] = Counter()
    hist: dict[str, list[int]] = {}
    under: Counter[str] = Counter()
    declared: Counter[str] = Counter()
    short = 0
    for decl, content in rows:
        if time.monotonic() > t0 + SECONDS_MAX:
            break
        s = content.strip()
        if len(s) < ld._MIN_CHARS:
            short += 1
            continue
        lang, prob = ident.classify(s[: ld._MAX_CHARS])
        lang, prob = str(lang), float(prob)
        tops[lang] += 1
        hist.setdefault(lang, [0] * BINS)[_bin(prob)] += 1
        if prob < ld._MIN_PROB:
            under[lang] += 1
        d = _bare(decl)
        if d:
            gated = lang if (lang in ld.SUPPORTED and prob >= ld._MIN_PROB) else None
            declared[
                "no_decision" if gated is None else ("agrees" if gated == d else "disagrees")
            ] += 1
    shown = [lang for lang, _n in tops.most_common(LANGS_SHOWN)]
    langs: dict[str, Any] = {
        lang: {"n": tops[lang], "under_min_prob": under[lang], "hist": _hist_text(hist[lang])}
        for lang in shown
    }
    rest = [lang for lang in tops if lang not in shown]
    if rest:
        merged = [sum(hist[lang][b] for lang in rest) for b in range(BINS)]
        langs["other"] = {
            "n": sum(tops[lang] for lang in rest),
            "under_min_prob": sum(under[lang] for lang in rest),
            "hist": _hist_text(merged),
            "languages": len(rest),
        }
    out.update(
        {
            "read": len(rows),
            "under_min_chars": short,
            "classified": sum(tops.values()),
            "seconds": round(time.monotonic() - t0, 2),
            "capped_by": "time"
            if time.monotonic() > t0 + SECONDS_MAX
            else ("count" if len(rows) >= SAMPLE_MAX else "store size"),
            "by_top_language": langs,
            "declared": {
                "agrees": declared["agrees"],
                "disagrees": declared["disagrees"],
                "no_decision": declared["no_decision"],
            },
            "hist_bins": "20 counts, comma-separated, bins of 0.05 from 0.00; the last is 0.95 to 1.00",
        }
    )
    return out


def diagnostics_member(max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
    """The slot's producer: never raises; over ``max_bytes`` the histograms go first, then the listed languages."""
    import json

    try:
        out = measure()
    except Exception as exc:  # noqa: BLE001 - a bundle member must never raise
        # The class only: the engine's own words can quote a stored value.
        return {
            "error": type(exc).__name__,
            "error_words": "withheld",
        }

    def size() -> int:
        return len(json.dumps(out, separators=(",", ":")))

    langs = out.get("by_top_language") or {}
    if size() > max_bytes:
        for v in langs.values():
            v.pop("hist", None)
        out["cut"] = "histograms dropped to fit"
    while size() > max_bytes and len(langs) > 1:
        langs.pop(next(reversed(langs)))
        out["cut"] = "histograms and the least frequent languages dropped to fit"
    if size() > max_bytes:
        out["over_budget"] = True
    return out
