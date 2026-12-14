#!/usr/bin/env python3
"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Offline lint for the parallel-session law-catalog enrichment file
(``configs/legal_sources_generated.yml`` — contract + session prompt in
docs/design/LAW_SOURCES_ACQUISITION_2026-07-17.md). Run it BEFORE committing a
generated batch:

    python3 scripts/validate_legal_catalog.py [generated.yml] [--curated legal_sources.yml]

Checks: schema tag · required fields · ISO-2-shaped country codes (+ eu/int) ·
language-code shape · URL shape · in-file and vs-curated dedup · the mandatory
``verification`` block with a valid status · dated ``official_count`` (a count
without ``as_of``+``source_url`` is treated as estimated → ERROR: counts are only
ever read off the official page). Reports per-row errors + a verification-status
tally, and LISTS every ``lead`` (unverified) row for the maintainer's explicit
decision. Exit 0 = clean (leads may still be present — they are listed, not
auto-failed; the maintainer decides). Exit 1 = structural errors.

Calibrated against the first 8 real batches (2026-07-17):
- ``structured.api`` / ``structured.bulk`` accept a URL OR a short descriptive
  phrase — they are adapter-planning metadata, not fetch targets.
- an ``http://`` URL in a fetch-target field is a WARNING, not an error: an
  http-only official portal is a real thing in some jurisdictions, and silently
  rewriting it to https:// would fabricate a capability. It is listed for the
  maintainer; the fetcher never silently upgrades or downgrades.
- ``domain`` may be omitted ONLY on a ``lead`` row — the honest-gap record for a
  jurisdiction with no working portal (e.g. Yemen). The app-side loader already
  skips domain-less rows, so a gap record can never become a Source.
- the in-file dedup key is ``(domain, kind, country)``: one host legitimately
  carries two roles (a consolidated codes portal AND the gazette), and a
  multi-country platform (PacLII) carries one role for several jurisdictions.
  Registration must later collapse them onto the one Source row (Source.domain
  is unique).

Never edits anything — it proposes; the human vets (the house review gate).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - environment guidance, not logic
    sys.exit("pyyaml is required: pip install pyyaml")

_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GENERATED = _ROOT / "configs" / "legal_sources_generated.yml"
DEFAULT_CURATED = _ROOT / "configs" / "legal_sources.yml"

SCHEMA = "oo-legal-catalog-gen-1"
COUNTRY_RE = re.compile(r"^[a-z]{2}$")
LANG_RE = re.compile(r"^[a-z]{2,3}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")
VERIFICATION_STATUSES = ("fetched", "search-verified", "lead")

#: A ``gazette_feed`` is a MACHINE ENDPOINT, so its tier vocabulary is deliberately
#: narrower than a source row's: a feed either answered when someone asked it, or it
#: did not. There is no meaningful "search-verified" middle for a feed — a search
#: snippet can say a site exists, never that a URL serves a parseable feed — so
#: admitting that status would create a tier nothing could ever mean.
#:
#: WHY THIS FIELD EXISTS AT ALL (2026-09-07): the row-level ``verification.status``
#: is about the PORTAL and says nothing about the feed. All four rows carrying a
#: ``gazette_feed`` are ``fetched`` at row level, and one of them — impo.com.uy — has
#: a feed the producing session never fetched, whose own ``notes`` say it is the
#: site's generic WordPress /feed/ of news posts and to "verify before relying on it
#: for gazette monitoring". Reading the row status as the feed's status would have
#: wired a news feed in as Uruguay's official gazette: a fabricated coverage claim,
#: not a broken fetch. Hence a separate, mandatory tier per feed.
FEED_VERIFICATION_STATUSES = ("fetched", "lead")
LEGAL_SYSTEMS_RE = re.compile(r"^(civil_law|common_law|mixed(:.+)?|religious|customary)$")
SOURCE_TYPES = ("legal", "ip", "case_law", "gazette")
SPECIAL_COUNTRIES = ("eu", "int")


def _form(value):
    """A country in ONE spelling, for comparing keys: ``uk``, ``GB`` and ``GBR`` are the same jurisdiction, and a
    duplicate guard that read the raw text would stop firing across the two forms (S05-02 S3)."""
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from src.catalog.countries import config_country

    return config_country(value)


def _is_wire_country(value: object) -> bool:
    """The shipped catalogues' own form (uppercase alpha-3, S05-02 S3): a session's raw output arrives in
    lowercase alpha-2 and the committed file holds this, so the shape check reads both. Which of the two a COMMITTED
    catalogue holds is ``tests/test_config_country_rewrite.py``'s question."""
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from src.catalog.countries import country_payload_iso3

    return isinstance(value, str) and len(value) == 3 and value.isupper() and country_payload_iso3(value) == value

#: Q924 = a's tier, validated here so a typo cannot reach the coverage surface as an
#: unverified row nobody meant. See ``src/law/catalog.py``'s ``VERIFIED_TIERS`` for why
#: this is a DIFFERENT question from ``verification.status`` above: that one is about the
#: research (does the portal exist), this one about this app (has an adapter read it).
VERIFIED_TIERS = ("live", "fixture", "unverified")

#: Read from the model rather than restated, so the catalogue and the renderer can never
#: disagree about which licences exist.
try:  # pragma: no cover - the fallback only fires for a standalone run without src/
    from src.law.model import LICENCES as _LICENCES

    LICENCE_IDS = frozenset(_LICENCES)
except Exception:  # noqa: BLE001
    LICENCE_IDS = frozenset()


def _err(errors: list[str], where: str, msg: str) -> None:
    errors.append(f"{where}: {msg}")


def _declaration_errors(errors: list[str], where: str, d: dict) -> None:
    """A document row's optional ``identity`` / ``doc_type`` / ``translation_kind`` declaration (v0.6.0 C-L2).

    The rule lives in ``src/law/declared.py`` and is imported rather than restated, so what this tool passes is exactly
    what the tracker applies: a validator with its own copy of the rule is how a row comes to pass here and then be
    quietly treated as undeclared at track time."""
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from src.law.declared import declaration_problems

    for problem in declaration_problems(d):
        _err(errors, where, problem)


def _check_url(
    errors: list[str],
    warnings: list[str],
    where: str,
    field: str,
    value,
    *,
    allow_text: bool = False,
) -> None:
    if value in (None, "", "none"):
        return
    if not isinstance(value, str):
        _err(errors, where, f"{field} must be a string (got {value!r})")
        return
    if value.startswith("https://"):
        return
    if value.startswith("http://"):
        warnings.append(
            f"{where}: {field} is http-only ({value!r}) — kept as recorded; confirm "
            "https is genuinely unavailable before any fetch (never silently upgraded)"
        )
        return
    if allow_text:
        return  # descriptive adapter-planning metadata, not a fetch target
    _err(errors, where, f"{field} must be an https:// URL (got {value!r})")


def _check_feed_verification(errors: list[str], where: str, s: dict) -> None:
    """A ``gazette_feed`` must carry its OWN tier — see FEED_VERIFICATION_STATUSES.

    The scope fence for this vertical is that every committed endpoint is fetched by
    the session that commits it and tiered, and that a ``lead`` ships disabled. A feed
    is an endpoint, so it owes a tier; without one there is no way to tell a feed
    somebody actually fetched from a URL somebody wrote down. A row with no
    ``gazette_feed`` owes nothing.
    """
    feed = s.get("gazette_feed")
    if not feed:
        if s.get("gazette_feed_verification"):
            _err(errors, where, "gazette_feed_verification without a gazette_feed")
        return
    ver = s.get("gazette_feed_verification")
    if not isinstance(ver, dict):
        _err(
            errors,
            where,
            "a gazette_feed must carry gazette_feed_verification {status, evidence} — the "
            "row's own verification.status is about the PORTAL and says nothing about "
            "whether this URL serves a feed",
        )
        return
    status = ver.get("status")
    if status not in FEED_VERIFICATION_STATUSES:
        _err(
            errors,
            where,
            f"gazette_feed_verification.status must be one of {FEED_VERIFICATION_STATUSES} "
            f"(got {status!r})",
        )
    elif status == "fetched" and not ver.get("retrieved_at"):
        _err(errors, where, "a fetched gazette_feed must carry gazette_feed_verification.retrieved_at")
    if not ver.get("evidence"):
        _err(errors, where, "gazette_feed_verification.evidence is required — what was observed")


def _subdivisions_errors(errors: list[str], where: str, s: dict) -> None:
    """A source row's optional ``subdivisions`` (R1000): ``[all]`` or ISO 3166-2 codes of the row's own country.

    It is what puts a subnational jurisdiction on the coverage report's reachable side, so a code of another country or
    a non-code would put a jurisdiction there on the strength of a typo. The code check is the law model's own
    (``subdivision_for``), imported rather than restated."""
    if "subdivisions" not in s:
        return
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from src.catalog.countries import to_iso3
    from src.law.model import LawModelError, subdivision_for
    from src.law.subnational import SubnationalRosterUnreadable, load_roster, withdrawn_codes

    try:
        roster_read = load_roster() is not None
    except SubnationalRosterUnreadable:
        roster_read = False
    if not roster_read:
        # Without the roster a withdrawn code cannot be told from a current one, so nothing here is accepted unchecked.
        _err(errors, where, "subdivisions cannot be checked: configs/legal_subnational.yml is absent or unreadable")
        return
    items = s.get("subdivisions")
    if not isinstance(items, list) or not items:
        _err(errors, where, "subdivisions must be a non-empty list of ISO 3166-2 codes, or [all]")
        return
    country = str(s.get("country") or "")
    alpha3 = to_iso3(country) or country.upper()
    for item in items:
        if isinstance(item, str) and item.strip().lower() == "all":
            continue
        if not isinstance(item, str):
            # The report reads a source's list as codes; a relation mapping there would be dropped without a word.
            _err(errors, where, f"subdivisions: {item!r} must be an ISO 3166-2 code (a relation id belongs on a document row)")
            continue
        try:
            sub = subdivision_for(item, jurisdiction_alpha3=alpha3)
        except LawModelError:
            _err(errors, where, f"subdivisions: {item!r} is not an ISO 3166-2 code of the row's country {country!r}")
            continue
        current = withdrawn_codes().get(sub.key)
        if current:
            _err(errors, where, f"subdivisions: {sub.key} is a withdrawn ISO 3166-2 code; list {current}")


def validate(generated: dict, curated: dict) -> dict:
    """Pure validation. Returns {errors, warnings, leads, tally, sources, documents}."""
    errors: list[str] = []
    warnings: list[str] = []
    leads: list[str] = []
    tally = dict.fromkeys(VERIFICATION_STATUSES, 0)

    if generated.get("schema") != SCHEMA:
        _err(errors, "top-level", f"schema must be {SCHEMA!r} (got {generated.get('schema')!r})")
    if not DATE_RE.match(str(generated.get("as_of", ""))):
        _err(errors, "top-level", "as_of must be YYYY-MM or YYYY-MM-DD")

    curated_domains = {s.get("domain") for s in curated.get("sources", [])}
    curated_docs = {
        (_form(d.get("jurisdiction")), d.get("url")) for d in curated.get("documents", [])
    }
    seen_domains: set[str] = set()

    seen_domain_kinds: set[tuple] = set()
    for i, s in enumerate(generated.get("sources", []) or []):
        where = f"sources[{i}] ({s.get('domain') or s.get('name', '?')})"
        ver = s.get("verification") or {}
        status = ver.get("status")
        required = ["name", "country", "languages", "source_type", "verification"]
        if status != "lead":
            required.append("domain")  # a domain-less row is only ever an honest-gap lead
        for field in required:
            if not s.get(field):
                _err(errors, where, f"missing required field {field!r}")
        country = s.get("country", "")
        if country not in SPECIAL_COUNTRIES and not COUNTRY_RE.match(str(country)) and not _is_wire_country(country):
            _err(errors, where, f"country must be ISO-2 lowercase, eu/int, or the shipped alpha-3 (got {country!r})")
        for lang in s.get("languages") or []:
            if not LANG_RE.match(str(lang)):
                _err(errors, where, f"language code {lang!r} is not ISO-shaped")
        if s.get("source_type") and s["source_type"] not in SOURCE_TYPES:
            _err(errors, where, f"source_type must be one of {SOURCE_TYPES}")
        ls = s.get("legal_system")
        if ls and not LEGAL_SYSTEMS_RE.match(str(ls)):
            _err(errors, where, f"legal_system {ls!r} is not in the vocabulary")
        for field in ("enumeration_url", "gazette_feed"):
            _check_url(errors, warnings, where, field, s.get(field))
        _check_feed_verification(errors, where, s)
        _subdivisions_errors(errors, where, s)
        st = s.get("structured") or {}
        for field in ("api", "bulk"):
            _check_url(errors, warnings, where, f"structured.{field}", st.get(field),
                       allow_text=True)
        oc = s.get("official_count")
        if oc is not None:
            if not isinstance(oc, dict) or not isinstance(oc.get("value"), int):
                _err(errors, where, "official_count must be {value:int, unit, as_of, source_url}")
            else:
                if not DATE_RE.match(str(oc.get("as_of", ""))):
                    _err(errors, where, "official_count.as_of missing/undated — a count is only "
                                        "ever READ OFF the official page, never estimated")
                _check_url(errors, warnings, where, "official_count.source_url",
                           oc.get("source_url"))
                # Q921 = a. A boolean, and only a literal `true` counts: `"yes"` and `1`
                # would both be truthy to a careless reader and would license a DIVISION
                # nobody declared.
                cd = oc.get("counts_documents")
                if cd is not None and cd is not True and cd is not False:
                    _err(errors, where,
                         "official_count.counts_documents must be true or false — it "
                         "licenses a division, so a truthy string is not a declaration")
                if cd is True and not oc.get("unit"):
                    _err(errors, where,
                         "official_count.counts_documents: true needs a unit — the claim "
                         "is that THIS unit counts the same objects a tracked document "
                         "is, and an unnamed unit cannot make it")
        # Q924 = a's per-source tier. OPTIONAL: a row without one is `unverified` by
        # absence, which is the honest state of almost every row in this catalogue. When
        # present it must be READABLE, because an unrecognised tier renders as unverified
        # — so a typo would silently DOWNGRADE a source somebody had verified, in the one
        # direction nobody would think to check.
        # Q927's licence, as a DEFAULT the documents of this source inherit (a document
        # may carry its own and override it). Validated against the model's registry so a
        # typo cannot reach a reader as "licence not recorded" — which would look like an
        # honest absence and is in fact a lost fact.
        lic = s.get("licence")
        if lic is not None and str(lic) not in LICENCE_IDS:
            _err(errors, where,
                 f"licence {lic!r} is not in src/law/model.py's LICENCES registry; add it "
                 "there (with its redistribution terms) rather than storing a free string")
        vt = s.get("verified")
        if vt is not None:
            if not isinstance(vt, dict):
                _err(errors, where, "verified must be {tier, as_of, method}")
            else:
                tier = vt.get("tier")
                if tier not in VERIFIED_TIERS:
                    _err(errors, where, f"verified.tier must be one of {VERIFIED_TIERS}")
                elif tier != "unverified":
                    if not DATE_RE.match(str(vt.get("as_of", ""))):
                        _err(errors, where,
                             "a verified source needs verified.as_of — a verification "
                             "with no date cannot be re-checked or aged out")
                    if not str(vt.get("method") or "").strip():
                        _err(errors, where,
                             "a verified source needs verified.method — WHAT was read, "
                             "so a reader can tell a fixture parse from a live fetch")
        if status not in VERIFICATION_STATUSES:
            _err(errors, where, f"verification.status must be one of {VERIFICATION_STATUSES}")
        else:
            tally[status] += 1
            if status == "lead":
                leads.append(where)
        if status in ("fetched", "search-verified") and not ver.get("retrieved_at"):
            _err(errors, where, "a verified row must carry verification.retrieved_at")
        dom = s.get("domain")
        if dom:
            key = (dom, s.get("kind"), _form(country))
            if key in seen_domain_kinds:
                _err(errors, where, "duplicate (domain, kind, country) within the generated file "
                                    "(one host may carry two ROLES — codes portal + gazette — or "
                                    "one role for SEVERAL jurisdictions — PacLII — but never two "
                                    "rows of the same role for the same jurisdiction)")
            seen_domain_kinds.add(key)
            seen_domains.add(dom)
            if dom in curated_domains:
                _err(errors, where, "domain already in the CURATED catalog (curated wins — "
                                    "remove this row, or move a correction INTO the curated file)")

    seen_docs: set[tuple] = set()
    for i, d in enumerate(generated.get("documents", []) or []):
        where = f"documents[{i}] ({d.get('url', '?')})"
        for field in ("jurisdiction", "title", "url", "verification"):
            if not d.get(field):
                _err(errors, where, f"missing required field {field!r}")
        _check_url(errors, warnings, where, "url", d.get("url"))
        _declaration_errors(errors, where, d)
        status = (d.get("verification") or {}).get("status")
        if status not in VERIFICATION_STATUSES:
            _err(errors, where, f"verification.status must be one of {VERIFICATION_STATUSES}")
        elif status == "lead":
            leads.append(where)
        dkey = (_form(d.get("jurisdiction")), d.get("url"))
        if dkey in seen_docs:
            _err(errors, where, "duplicate (jurisdiction, url) within the generated file")
        seen_docs.add(dkey)
        if dkey in curated_docs:
            _err(errors, where, "document already in the CURATED catalog (curated wins)")

    # The CURATED file's rows carry declarations too (it is where an operator will put a treaty), and nothing else here
    # reads them: the per-row check above covers only the generated file.
    for i, d in enumerate(curated.get("documents", []) or []):
        _declaration_errors(errors, f"curated documents[{i}] ({d.get('url', '?')})", d)
    for i, s in enumerate(curated.get("sources", []) or []):
        _subdivisions_errors(errors, f"curated sources[{i}] ({s.get('domain') or s.get('name', '?')})", s)

    # Rows that declare the SAME law must agree about it (one doc_type, at most one original), across both files.
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from src.law.declared import consistency_problems

    for problem in consistency_problems([*(curated.get("documents") or []), *(generated.get("documents") or [])]):
        _err(errors, "documents", problem)

    return {
        "errors": errors,
        "warnings": warnings,
        "leads": leads,
        "tally": tally,
        "sources": len(generated.get("sources", []) or []),
        "documents": len(generated.get("documents", []) or []),
    }


def main(argv: list[str]) -> int:
    gen_path = Path(argv[1]) if len(argv) > 1 and not argv[1].startswith("--") else DEFAULT_GENERATED
    curated_path = DEFAULT_CURATED
    if "--curated" in argv:
        curated_path = Path(argv[argv.index("--curated") + 1])
    if not gen_path.exists():
        print(f"nothing to validate: {gen_path} does not exist")
        return 0
    generated = yaml.safe_load(gen_path.read_text(encoding="utf-8")) or {}
    curated = yaml.safe_load(curated_path.read_text(encoding="utf-8")) or {} if curated_path.exists() else {}
    report = validate(generated, curated)
    print(f"sources: {report['sources']} · documents: {report['documents']} · "
          f"verification: {report['tally']}")
    if report["leads"]:
        print(f"\nUNVERIFIED LEADS ({len(report['leads'])}) — maintainer decision needed "
              f"(a lead was never loaded by the research session):")
        for line in report["leads"]:
            print(f"  ? {line}")
    if report["warnings"]:
        print(f"\nWARNINGS ({len(report['warnings'])}) — recorded as found, review before fetch:")
        for line in report["warnings"]:
            print(f"  ! {line}")
    if report["errors"]:
        print(f"\nERRORS ({len(report['errors'])}):")
        for line in report["errors"]:
            print(f"  ✗ {line}")
        return 1
    print("\nstructurally clean" + (" (leads above still need vetting)" if report["leads"] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
