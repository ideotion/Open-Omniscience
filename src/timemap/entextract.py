"""
Entity extractor — people and organizations, the third axis of space–time–WHO
(maintainer-ruled 2026-06-11). Treated as two SEPARATE classes by design: an
article about a person resists placement in space; an organization often
anchors to places differently — conflating them would blur both.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Explainable lexical heuristics, no NER model, bounded, snippet provenance,
every candidate marked deduced. Noisier than the date/location extractors by
nature — the notes say which rule fired so a human can judge.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

_MAX_SCAN = 60_000

# Honorifics that PRECEDE a person's name (high-precision person signal).
_HONORIFIC = (
    r"(?:President|Prime Minister|Chancellor|Minister|Senator|Governor|Mayor|"
    r"Mr|Mrs|Ms|Dr|Sir|Dame|Pope|King|Queen|Prince|Princess|General|Colonel|"
    r"Président|Présidente|Premier ministre|Chancelier|Ministre|Sénateur|Maire|"
    r"M\.|Mme|Herr|Frau|Señor|Señora)"
)
_PERSON_HONORIFIC_RE = re.compile(
    rf"\b{_HONORIFIC}\s+([A-ZÀ-Þ][\w'’-]+(?:\s+[A-ZÀ-Þ][\w'’-]+)?)"
)
# "Firstname Lastname" shape: two TitleCase words preceded by a LOWERCASE-
# initial word (excludes sentence openers AND TitleCase runs like headlines).
# Read as \b[a-zà-þ][\w'’-]* + _SHAPE_TAIL_RE, by _person_shapes.
_LOWER_START_RE = re.compile(r"\b[a-zà-þ]")
_SHAPE_RUN_RE = re.compile(r"[\w'’-]*")
_SHAPE_TAIL_RE = re.compile(r"[,;:]?\s+([A-ZÀ-Þ][a-zà-þ'’-]{2,})\s+([A-ZÀ-Þ][a-zà-þ'’-]{2,})\b")
# Organization tails (en/fr/de) + institutional heads.
_ORG_TAIL = (
    r"(?:Inc|Corp|Corporation|Ltd|LLC|PLC|SA|SE|AG|GmbH|SAS|SpA|NV|"
    r"Company|Group|Groupe|Bank|Banque|University|Université|Institute|Institut|"
    r"Ministry|Ministère|Agency|Agence|Authority|Commission|Committee|Comité|"
    r"Council|Conseil|Court|Cour|Police|Army|Armée|Parliament|Parlement|"
    r"Organization|Organisation|Association|Federation|Fédération|Union|Party|Parti)"
)
# Read as \b((?:[A-ZÀ-Þ][\w'’&.-]+\s+){0,3}_ORG_TAIL)(?![\w-]), by _org_phrases: up to three capitalized words, then the tail.
_UPPER_START_RE = re.compile(r"\b[A-ZÀ-Þ]")
_ORG_RUN_RE = re.compile(r"[\w'’&.-]*")
_ORG_REST_RE = re.compile(rf"\s+(?:[A-ZÀ-Þ][\w'’&.-]+\s+){{0,2}}{_ORG_TAIL}(?![\w-])")
_ORG_TAIL_RE = re.compile(rf"{_ORG_TAIL}(?![\w-])")
# Standalone acronyms (UN, NATO, FIFA, OPEC…): 2–6 caps, must repeat to count.
_ACRONYM_RE = re.compile(r"\b([A-Z]{2,6})\b")
_ACRONYM_STOP = frozenset(
    "I A AN THE OK USA UK EU US AI IT TV PDF HTML HTTP HTTPS API URL CEO CFO "
    "GDP USD EUR GBP AM PM Q1 Q2 Q3 Q4 COVID".split()
)
# Leading determiners never belong to the canonical org name.
_DETERMINERS = frozenset("the le la les l' der die das el los las un une una".split())


def _snippet(text: str, start: int, end: int, pad: int = 30) -> str:
    return text[max(0, start - pad) : min(len(text), end + pad)].replace("\n", " ").strip()


def _org_phrases(text: str) -> Iterator[tuple[int, int]]:
    """``(start, end)`` of each organization phrase, left to right, none overlapping.

    Every word start inside one unbroken run ("A-B-C") is followed by the same text once the run ends, so what follows is read once per
    run.
    """
    pos = run_end = 0
    rest: re.Match[str] | None = None
    while (m := _UPPER_START_RE.search(text, pos)) is not None:
        start = m.start()
        if start >= run_end:
            run_end = _ORG_RUN_RE.match(text, start + 1).end()  # type: ignore[union-attr]  # an empty match is a match
            rest = _ORG_REST_RE.match(text, run_end)
        found = rest if rest is not None and run_end > start + 1 else _ORG_TAIL_RE.match(text, start)
        if found is None:
            pos = start + 1
            continue
        yield start, found.end()
        pos = found.end()


def _person_shapes(text: str) -> Iterator[tuple[int, int, str, str]]:
    """``(start, end, first, last)`` of each mid-sentence "Firstname Lastname", left to right; one reading per run, as above."""
    pos = 0
    while (m := _LOWER_START_RE.search(text, pos)) is not None:
        run_end = _SHAPE_RUN_RE.match(text, m.end()).end()  # type: ignore[union-attr]
        tail = _SHAPE_TAIL_RE.match(text, run_end)
        if tail is None:
            pos = run_end  # every other start in this run ends the same way
            continue
        yield m.start(), tail.end(), tail.group(1), tail.group(2)
        pos = tail.end()


def extract_entities(text: str, *, limit: int = 6) -> dict:
    """``{"people": [...], "organizations": [...]}`` — DEDUCED candidates.

    Each entry: ``{name, mentions, snippet, note}``, ordered by mentions.
    People and organizations are separate lists by design (the maintainer's
    space–time–who ruling): they answer different questions and anchor to
    space differently. A name claimed by the organization rules never doubles
    as a person.
    """
    if not text:
        return {"people": [], "organizations": []}
    text = text[:_MAX_SCAN]

    orgs: dict[str, dict] = {}
    for start, end in _org_phrases(text):
        toks = text[start:end].split()
        while len(toks) > 1 and toks[0].lower() in _DETERMINERS:
            toks = toks[1:]  # "The Finance Ministry" -> "Finance Ministry"
        name = " ".join(toks)
        key = name.lower()
        if key in orgs:
            orgs[key]["mentions"] += 1
        else:
            orgs[key] = {
                "name": name,
                "mentions": 1,
                "snippet": _snippet(text, start, end),
                "note": "deduced: capitalized phrase ending in an organization word",
            }
    acro_counts: dict[str, int] = {}
    acro_first: dict[str, re.Match] = {}
    for m in _ACRONYM_RE.finditer(text):
        a = m.group(1)
        if a in _ACRONYM_STOP:
            continue
        acro_counts[a] = acro_counts.get(a, 0) + 1
        acro_first.setdefault(a, m)
    for a, n in acro_counts.items():
        if n >= 2 and a.lower() not in orgs:  # repetition required: one-off caps stay out
            m = acro_first[a]
            orgs[a.lower()] = {
                "name": a,
                "mentions": n,
                "snippet": _snippet(text, m.start(), m.end()),
                "note": "deduced: repeated acronym (organization assumed, unverified)",
            }

    org_words = {w.lower() for o in orgs.values() for w in o["name"].split()}
    people: dict[str, dict] = {}

    def _add_person(name: str, start: int, end: int, note: str) -> None:
        name = " ".join(name.split())
        key = name.lower()
        if any(w.lower() in org_words for w in name.split()):
            return  # claimed by an organization — never double-classed
        if key in people:
            people[key]["mentions"] += 1
        else:
            people[key] = {
                "name": name,
                "mentions": 1,
                "snippet": _snippet(text, start, end),
                "note": note,
            }

    for m in _PERSON_HONORIFIC_RE.finditer(text):
        _add_person(m.group(1), m.start(), m.end(), "deduced: name following an honorific/title")
    for start, end, first, last in _person_shapes(text):
        _add_person(
            f"{first} {last}", start, end,
            "deduced: mid-sentence Firstname-Lastname shape (weakest rule)",
        )

    rank = lambda d: sorted(d.values(), key=lambda e: -e["mentions"])[:limit]  # noqa: E731
    return {"people": rank(people), "organizations": rank(orgs)}
