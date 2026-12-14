"""Subnational law: the five families of Q903 (b), and where each jurisdiction stands (R1000; S07-03 S2, S3).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

R1000 (2026-12-10) confirmed Q903's recorded CONFLICT at 0.7, where the 0.7 gate placed it: US states, German
Länder, Canadian provinces, Swiss cantons and Indian states. This module is the coverage report's subnational
section, read by :func:`src.law.coverage.law_coverage_report` beside the floor and the world blocks (one report,
never a second one).

THE DENOMINATOR is ``configs/legal_subnational.yml``: 130 members in five families, each keyed by its ISO 3166-2
code (Q314 = a), plus each country's other first-level units under ``beyond_family`` (a federal district,
territories, union territories), which option (b)'s list does not name and which are therefore reported apart.

ONE STATE PER JURISDICTION, the floor's four, read the floor's way:

* ``tracked`` — this install HOLDS the text of a law document whose catalogue row declares this subdivision
  (``subdivision:``, :mod:`src.law.declared`). Nothing is inferred from a host, a URL or a title.
* ``verified-not-yet-tracked`` — a law-authority source in the CATALOGUE says it serves this subdivision
  (``subdivisions:``) and something recorded a verification of it (:func:`src.law.catalog.source_is_verified`).
* ``unverified`` — the only sources that name it are unverified: a catalogue row nobody verified, or a candidate
  lead in the subnational file. A candidate there is a lead by construction: nothing in that file is ever
  verified, fetched or registered, so it can never put a jurisdiction on the "verified" side.
* ``no-eligible-source`` — nothing eligible names it: no source at all, or only a candidate R1007 keeps off the
  catalogue (not the jurisdiction's own publisher, or no sound copyright basis), which the gate lists with its reason.
  Research to do, not a verdict on the jurisdiction.

It counts and lists and never divides: no share, no score.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from src.shared_text import frame, said, said_frames

_LOG = logging.getLogger(__name__)

SUBNATIONAL_PATH = Path(__file__).resolve().parents[2] / "configs" / "legal_subnational.yml"
SCHEMA = "oo-legal-subnational/1"

#: The roster's as-of date, mirrored as a source constant because the external-artifact registry pins
#: ``{file, const}``. A test asserts it equals the YAML's ``as_of`` (the coverage-floor precedent).
LEGAL_SUBNATIONAL_AS_OF = "2026-12-10"

#: The ruling this section implements, named in the payload so a reader can find it.
RULING = "R1000: Q903 (b) confirmed at 0.7, as the 0.7 gate placed it"

STATE_TRACKED = "tracked"
STATE_VERIFIED_UNTRACKED = "verified-not-yet-tracked"
STATE_UNVERIFIED = "unverified"
STATE_NO_SOURCE = "no-eligible-source"
STATES: tuple[str, ...] = (STATE_TRACKED, STATE_VERIFIED_UNTRACKED, STATE_UNVERIFIED, STATE_NO_SOURCE)
#: Only when the catalogue could not be read. Every jurisdiction is in this state then, and every other state is
#: null (never 0): "tracked" reads the catalogue's declarations too, so it is no more known than the rest (row 272).
STATE_UNCHECKED = "unchecked"

#: ``serves: [all]`` on a candidate, or ``subdivisions: [all]`` on a catalogue source: every MEMBER of the
#: family (never its ``beyond_family`` units, which a source must name one by one).
SERVES_ALL = "all"

_NON_LAW_CATEGORIES = frozenset({"ip", "case-law", "case_law"})

# Both sentences are locale keys in all twelve languages (row 206: a server caveat or method is never bare English).
_METHOD = (
    "The five families of the subnational roster (Q903 (b), R1000), each member keyed by its ISO 3166-2 code, with "
    "an OpenStreetMap relation id as the fallback. One state per jurisdiction: tracked (this install holds the text"
    " of a law whose catalogue row declares the subdivision), verified-not-yet-tracked (a verified law-authority "
    "catalogue source names the subdivision), unverified (only an unverified catalogue row or a candidate lead "
    "names it), no-eligible-source (nothing eligible names it; a candidate kept off the catalogue by R1007 does not"
    " count). Other first-level units of the same countries are reported apart, outside the family counts."
)
_METHOD_PLACING = (
    "A withdrawn ISO code is counted on its current code, and a tracked document whose subdivision is not on the "
    "roster is listed in tracked_subdivisions_not_listed."
)
_CAVEAT = (
    "A state is where the catalogue and this install stand, not a statement about a legal system: no-eligible-"
    "source does not mean that no source exists. A tracked document is an entry point, never a coverage claim. A "
    "candidate becomes a catalogue source only after the operator's live check of reachability, robots.txt, licence"
    " and format; 'not read' is a state. No fraction or score is computed."
)

class SubnationalRosterUnreadable(RuntimeError):
    """The roster file is there and cannot be used. Named by the error's class only, never a path or the file's text."""


def _codes(items: Any) -> list[dict]:
    return [m for m in (items or []) if isinstance(m, dict) and isinstance(m.get("code"), str)]


def roster_problems(data: Any) -> list[str]:
    """Every reason the parsed roster is unusable. ``[]`` when it is fine. Shared by the loader and the tests."""
    from src.law.model import LawModelError, subdivision_for

    if not isinstance(data, dict):
        return ["the roster is not a mapping"]
    problems: list[str] = []
    if data.get("schema") != SCHEMA:
        problems.append(f"schema must be {SCHEMA!r}")
    families = data.get("families")
    if not isinstance(families, list) or not families:
        return [*problems, "families must be a non-empty list"]
    seen: set[str] = set()
    ids: set[str] = set()
    for fam in families:
        if not isinstance(fam, dict) or not isinstance(fam.get("id"), str):
            problems.append("a family has no id")
            continue
        fid, country = fam["id"], fam.get("country")
        if fid in ids:
            problems.append(f"family {fid!r} is listed twice")
        ids.add(fid)
        for where in ("members", "beyond_family"):
            raw = fam.get(where) or []
            if len(_codes(raw)) != len(raw):
                problems.append(f"{fid}.{where}: every entry needs a code")
            for m in _codes(raw):
                for code in (m["code"], *(m.get("former_codes") or [])):
                    try:
                        sub = subdivision_for(code, jurisdiction_alpha3=str(country or ""))
                    except LawModelError:
                        problems.append(f"{fid}.{where}: {code!r} is not an ISO 3166-2 code of {country!r}")
                        continue
                    if sub.key in seen:
                        problems.append(f"{fid}.{where}: {sub.key} is listed twice")
                    seen.add(sub.key)
        if not _codes(fam.get("members")):
            problems.append(f"family {fid!r} lists no member")
    for cand in data.get("candidates") or []:
        if not isinstance(cand, dict):
            problems.append("a candidate is not a mapping")
            continue
        dom = cand.get("domain")
        if cand.get("family") not in ids:
            problems.append(f"candidate {dom!r} names no listed family")
        problems.extend(_r1007_problems(cand, dom))
        robots = cand.get("robots")
        if not isinstance(robots, dict) or not robots.get("state"):
            problems.append(f"candidate {dom!r}: robots must be recorded (state, note), 'not-read' included")
        if not cand.get("licence") or not cand.get("licence_basis"):
            problems.append(f"candidate {dom!r}: licence and licence_basis must be recorded")
        if not isinstance(cand.get("serves"), list) or not cand["serves"]:
            problems.append(f"candidate {dom!r}: serves must list subdivisions or [all]")
        else:
            fam = next((f for f in families if isinstance(f, dict) and f.get("id") == cand.get("family")), None)
            own = {str(code).upper() for f in ([fam] if fam else []) for where in ("members", "beyond_family")
                   for m in _codes(f.get(where)) for code in (m["code"], *(m.get("former_codes") or []))}
            for item in cand["serves"]:
                if not (isinstance(item, str) and (item.strip().lower() == SERVES_ALL or item.strip().upper() in own)):
                    # a typo would otherwise be dropped and its jurisdiction read "no-eligible-source" with no warning
                    problems.append(f"candidate {dom!r}: serves {item!r}, which is not [all] or a code of its family")
    return problems


#: R1007's four conditions for a source with no explicit licence, recorded per candidate. A candidate whose publisher
#: is not the jurisdiction's own, or whose copyright basis is absent or doubtful, stays off the catalogue: its
#: jurisdictions are reported unreached with the reason, and only a link and metadata are allowed there.
PUBLISHER_STATES = ("yes", "no", "not-read")
BASIS_KINDS = ("outside-copyright", "reproduction-permitted", "absent", "doubtful", "not-read")
_BASIS_NEEDS_CITATION = ("outside-copyright", "reproduction-permitted")
TERMS_STATES = ("allowed", "forbidden", "not-read")
TERMS_FORBIDDEN = "forbidden"
#: The robots state an operator records when robots.txt disallows the paths a source needs (never worked around).
ROBOTS_FORBIDDEN = "disallowed"
STATUS_LEAD = "lead"
STATUS_OFF = "off-catalogue"


def off_catalogue(cand: Mapping) -> bool:
    """True when R1007 keeps the candidate off the catalogue (its own status says so)."""
    return cand.get("status") == STATUS_OFF


def _r1007_problems(cand: Mapping, dom: object) -> list[str]:
    problems: list[str] = []
    pub = cand.get("publisher")
    official = pub.get("official") if isinstance(pub, dict) else None
    if official not in PUBLISHER_STATES:
        problems.append(f"candidate {dom!r}: publisher.official must be one of {', '.join(PUBLISHER_STATES)} (R1007 (a))")
    robots = cand.get("robots")
    robots_state = robots.get("state") if isinstance(robots, dict) else None
    terms = cand.get("terms")
    automated = terms.get("automated") if isinstance(terms, dict) else None
    if automated not in TERMS_STATES:
        problems.append(f"candidate {dom!r}: terms.automated must be one of {', '.join(TERMS_STATES)} (R1007 (b))")
    basis = cand.get("copyright_basis")
    kind = basis.get("kind") if isinstance(basis, dict) else None
    if kind not in BASIS_KINDS:
        problems.append(f"candidate {dom!r}: copyright_basis.kind must be one of {', '.join(BASIS_KINDS)} (R1007 (c))")
    elif kind in _BASIS_NEEDS_CITATION and not (isinstance(basis, dict) and str(basis.get("citation") or "").strip()):
        problems.append(f"candidate {dom!r}: a {kind} basis needs its citation (R1007 (c))")
    enacted = cand.get("enacted_text_only")
    if not isinstance(enacted, bool):
        # (d): annotations, headnotes, consolidation notes and translations can carry their own rights
        problems.append(f"candidate {dom!r}: enacted_text_only must be true or false (R1007 (d))")
    # Any one condition failing keeps the source off: (a) not the publisher, (b) robots or terms forbid automated
    # retrieval (terms that forbid bulk retrieval win over (c)), (c) no sound basis, (d) no enacted text alone.
    refused = (
        official == "no"
        or robots_state == ROBOTS_FORBIDDEN
        or automated == TERMS_FORBIDDEN
        or kind in ("absent", "doubtful")
        or enacted is False
    )
    status = cand.get("status")
    if status == STATUS_LEAD and refused:
        problems.append(f"candidate {dom!r}: it fails one of R1007's conditions, so status must be {STATUS_OFF!r} "
                        "with a reason")
    elif status == STATUS_OFF:
        if not refused:
            problems.append(f"candidate {dom!r}: {STATUS_OFF!r} needs a failed R1007 condition (publisher 'no', robots "
                            "or terms forbidden, a basis absent or doubtful, or enacted_text_only false)")
        if not str(cand.get("off_catalogue_reason") or "").strip():
            problems.append(f"candidate {dom!r}: {STATUS_OFF!r} needs off_catalogue_reason (R1007)")
    elif status != STATUS_LEAD:
        # The file's promise: nothing here is verified. A verified source belongs in the catalogue.
        problems.append(f"candidate {dom!r}: status must be {STATUS_LEAD!r} or {STATUS_OFF!r} "
                        "(a verified source goes in the catalogue)")
    return problems


@lru_cache(maxsize=4)
def _load_cached(path_str: str, mtime_ns: int) -> dict:
    del mtime_ns  # the cache key only: a changed file is read again
    try:
        data = yaml.safe_load(Path(path_str).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise SubnationalRosterUnreadable(f"the subnational roster could not be read ({type(exc).__name__})") from None
    problems = roster_problems(data)
    if problems:
        raise SubnationalRosterUnreadable(f"the subnational roster is malformed ({len(problems)} problem(s))")
    return data


def load_roster(path: Path | None = None) -> dict | None:
    """The parsed roster, ``None`` when the file is absent; :class:`SubnationalRosterUnreadable` when it is unusable."""
    p = path or SUBNATIONAL_PATH
    try:
        mtime = p.stat().st_mtime_ns
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SubnationalRosterUnreadable(f"the subnational roster could not be read ({type(exc).__name__})") from None
    return _load_cached(str(p), mtime)


def withdrawn_codes() -> dict[str, str]:
    """``{withdrawn ISO 3166-2 code: its current code}`` from the roster, ``{}`` when the roster cannot be read.

    A catalogue row declaring a withdrawn code is refused (:mod:`src.law.declared`, the catalogue validator) with the
    current code named, so one act can never be keyed under two codes of the same state."""
    try:
        roster = load_roster()
    except SubnationalRosterUnreadable:
        return {}
    return {} if roster is None else _code_index(roster)[1]


def _code_index(roster: Mapping) -> tuple[dict[str, tuple[str, bool]], dict[str, str]]:
    """``(current code -> (family id, is a member), former code -> current code)``."""
    where: dict[str, tuple[str, bool]] = {}
    former: dict[str, str] = {}
    for fam in roster["families"]:
        for group, is_member in (("members", True), ("beyond_family", False)):
            for m in _codes(fam.get(group)):
                where[m["code"].upper()] = (fam["id"], is_member)
                for old in m.get("former_codes") or []:
                    former[str(old).upper()] = m["code"].upper()
    return where, former


def _family_members(roster: Mapping, fid: str) -> list[str]:
    for fam in roster["families"]:
        if fam["id"] == fid:
            return [m["code"].upper() for m in _codes(fam.get("members"))]
    return []


def _named(serves: Any, fid: str | None, roster: Mapping, index: Mapping[str, tuple[str, bool]],
           former: Mapping[str, str]) -> set[str]:
    """The roster codes a source names. ``all`` needs the family; a code off the roster names nothing here."""
    out: set[str] = set()
    for item in serves or []:
        token = str(item).strip()
        if token.lower() == SERVES_ALL:
            if fid:
                out.update(_family_members(roster, fid))
            continue
        code = former.get(token.upper(), token.upper())
        if code in index:
            out.add(code)
    return out


def _source_family(source: Mapping, roster: Mapping) -> str | None:
    """A catalogue source's family, through its country (``subdivisions: [all]`` means that country's family)."""
    from src.catalog.countries import to_iso3

    a3 = to_iso3(str(source.get("country") or "")) or str(source.get("country") or "").upper()
    for fam in roster["families"]:
        if str(fam.get("country") or "").upper() == a3:
            return str(fam["id"])
    return None


def _tracked(docs: list, catalog: Mapping | None, index: Mapping, former: Mapping) -> tuple[set[str], list[str]]:
    """(roster codes a held document declares, declared keys not on the roster). Read through the ONE declaration path."""
    from src.law.declared import declared_for

    tracked: set[str] = set()
    off_roster: set[str] = set()
    if not catalog or not any("subdivision" in d for d in catalog.get("documents") or []):
        return tracked, []
    # The FULL catalogue, never the rows that declare: lane_sync reads the whole of it, and an old address two rows
    # claim declares nothing there, so it must declare nothing here either (the report and law.db agree).
    for d in docs:
        if (getattr(d, "category", None) or "").strip().lower() in _NON_LAW_CATEGORIES:
            continue
        if getattr(d, "baseline_text", None) is None:
            continue  # row 814's rule: a document none of whose text is held states nothing
        declared = declared_for(catalog, jurisdiction=d.jurisdiction, url=d.url)
        sub = declared.subdivision if declared is not None else None
        if sub is None:
            continue
        code = former.get(sub.key, sub.key)
        (tracked if code in index else off_roster).add(code)
    return tracked, sorted(off_roster)


def subnational_report(
    docs: list, catalog: Mapping | None, roster: Mapping | None = None, *, reason: str | None = None,
    roster_error: str | None = None,
) -> dict:
    """Pure: where each subnational jurisdiction of the five families stands.

    ``docs`` are the tracked :class:`LawDocument` rows, ``catalog`` the parsed law catalogue (``None`` = it could not
    be read, ``reason`` says why), ``roster`` the parsed subnational file (default: :func:`load_roster`;
    ``roster_error`` when the caller found it unreadable). Counts and lists only.
    """
    out: dict[str, Any] = {"ruling": RULING, **said_frames("method", frame(_METHOD), frame(_METHOD_PLACING)), **said("caveat", _CAVEAT)}
    if roster is None and roster_error is None:
        try:
            roster = load_roster()
        except SubnationalRosterUnreadable as exc:
            from src.monitoring.secret_scrub import http_detail

            roster_error = http_detail(exc)
    if roster is None:
        why = roster_error or "the subnational roster (configs/legal_subnational.yml) is absent"
        return {**out, "state": "unchecked", "reason": why, "as_of": None, "jurisdictions": None,
                **dict.fromkeys(("families", "by_state", "candidates", "tracked_subdivisions_not_listed"))}

    index, former = _code_index(roster)
    tracked, off_roster = _tracked(docs, catalog, index, former)
    verified: set[str] = set()
    unverified: set[str] = set()
    if catalog is not None:
        from src.law.catalog import source_is_law_authority, source_is_verified

        for s in catalog.get("sources") or []:
            if "subdivisions" not in s or not source_is_law_authority(s):
                continue
            listed = s.get("subdivisions") or []
            named = _named([x for x in listed if str(x).strip().lower() != SERVES_ALL], None, roster, index, former)
            whole = _named([x for x in listed if str(x).strip().lower() == SERVES_ALL], _source_family(s, roster),
                           roster, index, former)
            # A source's verification is of the source. It reaches a subdivision only when the source NAMES it: "[all]"
            # on a portal verified as a national source would put every state on the verified side with no state
            # section ever read, so "[all]" alone stays unverified.
            (verified if source_is_verified(s) else unverified).update(named)
            unverified.update(whole - named)
    for cand in roster.get("candidates") or []:
        if off_catalogue(cand):
            continue  # R1007: no eligible source; the gate lists it with its reason
        unverified.update(_named(cand.get("serves"), cand.get("family"), roster, index, former))

    def state_of(code: str) -> str:
        if code in tracked:
            return STATE_TRACKED
        if catalog is None:
            return STATE_UNCHECKED
        if code in verified:
            return STATE_VERIFIED_UNTRACKED
        if code in unverified:
            return STATE_UNVERIFIED
        return STATE_NO_SOURCE

    states = [*STATES, *([STATE_UNCHECKED] if catalog is None else [])]
    totals: dict[str, list[str]] = {st: [] for st in states}
    families = []
    for fam in roster["families"]:
        members = [m["code"].upper() for m in _codes(fam.get("members"))]
        beyond = [m["code"].upper() for m in _codes(fam.get("beyond_family"))]
        by_state: dict[str, list[str]] = {st: [] for st in states}
        for code in members:
            by_state[state_of(code)].append(code)
            totals[state_of(code)].append(code)
        beyond_state: dict[str, list[str]] = {st: [] for st in states}
        for code in beyond:
            beyond_state[state_of(code)].append(code)
        families.append({
            "id": fam["id"],
            "country": fam.get("country"),
            "label": fam.get("label"),
            "members": len(members),
            "states": {st: len(v) for st, v in by_state.items()},
            "by_state": by_state,
            "beyond_family": {st: v for st, v in beyond_state.items() if v},
        })
    if catalog is None:
        # Nothing was looked up: each family's states and lists are null except unchecked (row 272's rule).
        for fam in families:
            fam["states"] = {st: (v if st == STATE_UNCHECKED else None) for st, v in fam["states"].items()}
            fam["by_state"] = {st: (v if st == STATE_UNCHECKED else None) for st, v in fam["by_state"].items()}
    return {
        **out,
        "state": "checked" if catalog is not None else "unchecked",
        "reason": None if catalog is not None else (reason or "the law catalogue could not be read"),
        "as_of": roster.get("as_of"),
        "jurisdictions": sum(f["members"] for f in families),
        "families": families,
        "by_state": {st: (None if catalog is None and st != STATE_UNCHECKED else len(v)) for st, v in totals.items()},
        "candidates": [
            {k: cand.get(k) for k in ("domain", "family", "serves", "status", "catalogued_host", "robots", "terms",
                                      "licence", "publisher", "copyright_basis", "enacted_text_only",
                                      "off_catalogue_reason")}
            for cand in roster.get("candidates") or []
        ],
        "tracked_subdivisions_not_listed": off_roster,
    }


def unreached_markdown(report: Mapping) -> str:
    """S3: the jurisdictions the report does not show as tracked, as the gate's section 3 table (one line per state).

    Built from the report itself, so the gate's list and the report cannot disagree. ``beyond_family`` units are
    listed too: they are beyond 0.7's reach by ruling and are the backlog's (0.9 row H, Q118).
    """
    lines = ["| Family | State | Jurisdictions |", "|---|---|---|"]
    for fam in report.get("families") or []:
        for st, codes in fam["by_state"].items():
            if codes is None:
                continue
            if st == STATE_TRACKED or not codes:
                continue
            lines.append(f"| {fam['id']} ({fam['country']}) | {st} | {', '.join(codes)} |")
        for st, codes in (fam.get("beyond_family") or {}).items():
            lines.append(f"| {fam['id']} ({fam['country']}), beyond the family | {st} | {', '.join(codes)} |")
    off = [c for c in report.get("candidates") or [] if off_catalogue(c)]
    if off:
        lines += ["", "Candidates kept off the catalogue by R1007 (link and metadata only):", "",
                  "| Family | Domain | Serves | Reason |", "|---|---|---|---|"]
        for c in off:
            serves = ", ".join(str(x) for x in c.get("serves") or [])
            lines.append(f"| {c.get('family')} | {c.get('domain')} | {serves} | {c.get('off_catalogue_reason')} |")
    return "\n".join(lines)
