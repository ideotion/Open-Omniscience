"""
Load and seed the worldwide law & IP catalog.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``sources:`` from ``configs/legal_sources.yml`` are seeded as ordinary ingestible /
searchable :class:`Source` rows (``source_type`` legal/ip), so worldwide legal portals
flow through the *same* ethical pipeline as news. ``documents:`` are registered as
tracked :class:`LawDocument` rows (baseline → diff → flag). Both are idempotent and seed
on first run, so the vertical is **on by default** without fabricating anything: a record
appears only for a real official URL, and text is only ever stored from a real fetch.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path

import yaml
from sqlalchemy.orm import Session, defer

from src.catalog.countries import config_country
from src.database.models import LawDocument
from src.ingest.seed_sources import SeedResult, _load_safe_yaml, _parsed_catalogue
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

LEGAL_CATALOG_PATH = Path(__file__).resolve().parents[2] / "configs" / "legal_sources.yml"
# The parallel-internet-session enrichment file (maintainer-ruled 2026-07-17; contract +
# session prompt in docs/design/LAW_SOURCES_ACQUISITION_2026-07-17.md). Vetted before commit
# (scripts/validate_legal_catalog.py + PR review); merged CURATED-WINS below, so a generated
# row can extend the catalog but never override a hand-curated entry.
GENERATED_CATALOG_PATH = (
    Path(__file__).resolve().parents[2] / "configs" / "legal_sources_generated.yml"
)


#: The one jurisdiction whose STORED code is not its ISO alpha-2. The catalogue spells the United Kingdom ``uk``
#: and so do the rows an install already holds (the store migration leaves a code with no ISO meaning as it is),
#: so a document read from the catalogue has to land on that spelling or it would be a second row beside the first.
_LAW_JURISDICTION_STORED = {"gb": "uk"}


def law_jurisdiction(value):
    """A catalogue's ``jurisdiction`` in the form the ``law_documents`` rows hold it (S05-02 S3).

    The shipped catalogue speaks the wire's alpha-3 (``GBR``, ``EUU``, ``INT``); the rows hold lowercase alpha-2
    (``fr``) and the three non-ISO codes ``uk``, ``eu`` and ``int``. A catalogue written in either form reads
    the same, and a value this cannot place comes back as written."""
    code = config_country(value)
    return _LAW_JURISDICTION_STORED.get(code, code) if isinstance(code, str) else code


class LawCatalogUnreadable(RuntimeError):
    """A catalogue file that is there and cannot be used: it could not be read, is not valid YAML, or is not shaped like
    a catalogue. Unreadable is not absent: only a missing file reads as an empty catalogue, and every other failure
    ends the load with this, named by the file and the error's CLASS only (never a path, a line or the file's text)."""


def _unreadable(path: Path, why: str) -> LawCatalogUnreadable:
    return LawCatalogUnreadable(f"the law catalogue {path.name} could not be read ({why})")


def _read_catalog_yaml(path: Path) -> dict:
    # The error is RAISED outside the ``except`` blocks, so it carries no ``__context__``: the scrubs that walk a
    # chain would otherwise reduce a UnicodeError's chain to its class and lose the file's name.
    failed = ""
    raw = ""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"sources": [], "documents": []}
    except (OSError, UnicodeError) as exc:
        failed = type(exc).__name__
    if failed:
        raise _unreadable(path, failed)
    data: object = None
    try:
        # The seed catalogue's loader (libyaml where the wheel has it): the generated file is 297 KB and the pure-Python
        # parse cost 0.43 s, twice per boot; libyaml's is 0.044 s and its parsed objects are identical (pinned in
        # tests/test_law_catalog_loader.py on both real files).
        data = _parsed_catalogue(raw, _load_safe_yaml)
    except (yaml.YAMLError, ValueError) as exc:
        # ValueError: PyYAML's constructor, not its parser, rejects an impossible date (``2026-13-45``), and that error is not a
        # YAMLError; under both loaders it would have left this function as a bare ValueError carrying the file's text.
        failed = type(exc).__name__
    if failed:
        raise _unreadable(path, failed)
    if data is None:  # an empty file is an empty catalogue, as it always was
        data = {}
    if not isinstance(data, dict) or any(not isinstance(data.get(key, []), list) for key in ("sources", "documents")):
        raise _unreadable(path, "it is not shaped like a catalogue")
    # ``data`` may be the parse the process holds for every reader (``_parsed_catalogue``): what is returned is the caller's
    # own, deeply copied (the entries are written below, ``load_legal_catalog`` marks and merges them, and the adapters and
    # the coverage page read their nested ``verification`` blocks).
    sources = [
        copy.deepcopy(s)
        for s in data.get("sources", [])
        if isinstance(s, dict) and s.get("name") and s.get("domain")
    ]
    documents = [
        copy.deepcopy(d)
        for d in data.get("documents", [])
        if isinstance(d, dict) and d.get("url") and d.get("jurisdiction")
    ]
    # The catalogue's country values are in the wire's form; every consumer below reads the app's own.
    for entry in (*sources, *documents):
        if "country" in entry:
            entry["country"] = config_country(entry["country"])
    for d in documents:
        d["jurisdiction"] = law_jurisdiction(d["jurisdiction"])
    return {"sources": sources, "documents": documents}


def load_legal_catalog(path: Path | None = None, generated_path: Path | None = None) -> dict:
    """Return ``{"sources": [...], "documents": [...]}`` — the curated catalog merged with
    the (optional) generated enrichment file, CURATED WINS on a source ``domain`` or a
    document ``(jurisdiction, url)`` collision. No generated file → byte-identical to the
    curated-only behavior. Extra metadata fields on generated entries (languages,
    enumeration_url, official_count, structured, verification…) ride along untouched for
    downstream consumers (adapters, the coverage diagnostic).

    A generated row is marked ``_generated: True`` so registration-time consumers can
    apply the review-before-enable posture (seed DISABLED, skip unverified leads) without
    a second file read; planning consumers can ignore the marker."""
    merged = _read_catalog_yaml(path or LEGAL_CATALOG_PATH)
    gen = _read_catalog_yaml(generated_path or GENERATED_CATALOG_PATH)
    if gen["sources"]:
        seen = {s["domain"] for s in merged["sources"]}
        for s in gen["sources"]:
            if s["domain"] not in seen:
                s["_generated"] = True
                merged["sources"].append(s)
    if gen["documents"]:
        seen_docs = {(d["jurisdiction"], d["url"]) for d in merged["documents"]}
        for d in gen["documents"]:
            if (d["jurisdiction"], d["url"]) not in seen_docs:
                d["_generated"] = True
                merged["documents"].append(d)
    return merged


#: A ``gazette_feed`` becomes a live ``rss_url`` only at this tier. See
#: ``FEED_VERIFICATION_STATUSES`` in ``scripts/validate_legal_catalog.py`` for why a feed
#: carries its own tier rather than inheriting the row's: the row status is about the
#: PORTAL, and one of the four rows carrying a feed (impo.com.uy) has a feed nobody ever
#: fetched, which its own notes describe as the site's generic WordPress news feed.
_WIREABLE_FEED_STATUS = "fetched"


def feed_rss_url(source: dict) -> str | None:
    """Pure: the ``rss_url`` this catalog row contributes, or ``None``.

    S2 of the law-vertical brief (2026-07-17), built 2026-09-07. Four generated rows
    carry a ``gazette_feed`` — an official gazette's own RSS — and none of them ever
    became an ``rss_url``, so the cheapest real coverage in the vertical sat in the
    catalog unused while the normal ingest pipeline was right there.

    A feed is promoted ONLY when its own ``gazette_feed_verification.status`` is
    ``fetched``, i.e. the producing session actually asked that URL and recorded what
    came back. A ``lead`` feed is kept in the catalog (it is a real research lead) and
    is never fetched, exactly as a ``lead`` source is. An explicit ``rss_url`` already
    on the row always wins — this only ever fills an absence.
    """
    if source.get("rss_url"):
        return None
    feed = source.get("gazette_feed")
    if not feed:
        return None
    ver = source.get("gazette_feed_verification") or {}
    if ver.get("status") != _WIREABLE_FEED_STATUS:
        return None
    return str(feed)


#: Q924 = a: "each source carries ``verified: live | fixture | unverified`` with a date;
#: the UI shows it". THREE tiers, and the middle one is the honest majority of this
#: catalogue today.
#:
#: THIS IS NOT ``verification.status``, AND CONFLATING THE TWO WOULD BE THE WHOLE DEFECT.
#: That field is about the RESEARCH: did the session that wrote this row confirm the
#: portal exists (``fetched`` / ``search-verified`` / ``lead``)? This one is about THIS
#: APP: has an adapter in this tree actually read a document from this source, and
#: against what? A portal can be ``fetched`` by a researcher's browser and ``unverified``
#: here, which is exactly the state 276 of the 277 rows are in.
VERIFIED_TIERS: tuple[str, ...] = ("live", "fixture", "unverified")

#: What each tier CLAIMS, in one sentence. The claims are deliberately narrow: "an
#: adapter read a document" is not "this source works", and a surface that renders the
#: tier without the sentence invites the stronger reading.
VERIFIED_TIER_NOTES: dict[str, str] = {
    "live": "an adapter in this tree read a document fetched from this source's own host",
    "fixture": (
        "an adapter in this tree read a stored fixture of this source's format; the "
        "live host has not answered here"
    ),
    "unverified": "no adapter has read anything from this source, live or stored",
}


def verified_tier(source: dict) -> dict:
    """Pure: this source's Q924 tier, its date and its method — never inferred.

    A row with no ``verified`` block is ``unverified`` with NO date, because "nobody
    recorded a verification" is what that state means and stamping it with today's date
    would turn an absence into a measurement. The tier is likewise never derived from
    ``verification.status``: a researcher confirming a portal exists says nothing about
    whether this app can read it.

    An unknown tier degrades to ``unverified`` and says so in ``note``, rather than
    raising: this is read on a rendering path, and a catalogue typo should show as an
    unverified row rather than as a 500 on the coverage surface.
    """
    block = source.get("verified")
    if not isinstance(block, dict):
        return {"tier": "unverified", "as_of": None, "method": None,
                "note": VERIFIED_TIER_NOTES["unverified"]}
    tier = str(block.get("tier") or "").strip().lower()
    if tier not in VERIFIED_TIERS:
        return {
            "tier": "unverified",
            "as_of": None,
            "method": None,
            "note": VERIFIED_TIER_NOTES["unverified"],
            "unreadable_tier": block.get("tier"),
        }
    return {
        "tier": tier,
        "as_of": block.get("as_of"),
        "method": block.get("method"),
        "note": VERIFIED_TIER_NOTES[tier],
    }


def counts_documents(official_count: dict | None) -> bool:
    """Pure: may a coverage figure DIVIDE by this count? (Q921 = a)

    ``True`` only when the row says so IN SO MANY WORDS. The catalogue's counts are in
    codes, acts, volumes, gazette issues, treaties and cases; a volume or an issue
    contains many acts, so dividing a tracked-document count by one of those produces a
    percentage of nothing. Ruling 47's rail says to "declare it explicitly on each
    catalog entry rather than inferring it from the unit string", and this is that
    declaration — absent means REFUSE, which is what ``src/law/coverage.py`` has always
    done and now does for a stated reason rather than for all of them at once.
    """
    return bool(isinstance(official_count, dict) and official_count.get("counts_documents") is True)


#: Q919 = a: "each law authority is a ``Source`` row with ``source_type=\"law\"``, so the
#: Sources tab, coverage and qualification see it like any other source."
LAW_SOURCE_TYPE = "law"

#: The catalogue's OWN types that describe a law authority, and therefore become ``law``
#: on the Source row. ``ip`` (10 rows) does NOT: an intellectual-property office is a
#: registry, not a law authority, and Q919 names the latter. ``case_law`` (2 rows) does
#: not either, for a stronger reason — Q902's (e) was NOT CHOSEN, so admitting those two
#: rows under the law type would quietly enter a document class this cycle declined.
LAW_AUTHORITY_TYPES: frozenset[str] = frozenset({"legal", "gazette"})

#: The token those rows carried BEFORE Q919. Readers accept both, because a store
#: mid-migration and a corpus restored from an older backup both legitimately hold the
#: old one, and a classifier that recognised only the new token would silently drop 190
#: law portals out of the law provenance class on exactly those stores.
LEGACY_LAW_SOURCE_TYPES: frozenset[str] = frozenset({"legal"})


def source_type_for(source: dict) -> str:
    """Pure: the ``source_type`` this catalogue row's Source row carries (Q919).

    A row whose catalogue type is not a law-authority type keeps its own: this is a
    rename of one class, not a flattening of four into one.
    """
    declared = str(source.get("source_type") or "").strip().lower()
    return LAW_SOURCE_TYPE if declared in LAW_AUTHORITY_TYPES else (declared or "legal")


def is_law_source_type(source_type: str | None) -> bool:
    """Does this token name a law authority — under either vocabulary?

    The ONE place the pair is written. Two call sites each spelling
    ``in ("law", "legal")`` is how one of them comes to be updated and the other not.
    """
    token = (source_type or "").strip().lower()
    return token == LAW_SOURCE_TYPE or token in LEGACY_LAW_SOURCE_TYPES


#: ``verification.status`` values that say a researcher actually reached the portal: ``fetched`` (the session loaded it) or
#: ``search-verified`` (its existence was confirmed from search results). ``lead`` is a domain nobody loaded. The ONE spelling of
#: "verified" for the review-before-enable posture, read by :func:`registrable_documents` and the coverage-floor report alike.
RESEARCH_VERIFIED_STATUSES: tuple[str, ...] = ("fetched", "search-verified")


def source_is_law_authority(source: dict) -> bool:
    """Pure: does this row describe a law authority (Q919)? An ``ip`` office and a ``case_law`` row do not, so neither
    makes a country's law reachable. Read through :func:`source_type_for` and :func:`is_law_source_type`, so a row that declares no
    type (which :func:`source_type_for` reads as the legacy ``legal``) is a law authority here exactly as it is everywhere else."""
    return is_law_source_type(source_type_for(source))


def source_is_verified(source: dict) -> bool:
    """Pure: has anything recorded a verification of this row? EITHER the research channel (``verification.status`` fetched or
    search-verified) OR this app's own (Q924: an adapter read a live host or a stored fixture of it). The two stay apart
    everywhere they are shown; they are joined only here, to answer the one yes/no the coverage floor asks. A row that records
    neither is unverified (nobody recorded one), however well known its host is.

    Read on a rendering path, so it degrades like :func:`verified_tier` does: a ``verification`` that is not a mapping, or a status
    spelled with a capital or a stray space, is read as what it plainly says rather than raising and taking the whole coverage
    report with it."""
    block = source.get("verification")
    status = str(block.get("status") or "").strip().lower() if isinstance(block, dict) else ""
    return status in RESEARCH_VERIFIED_STATUSES or verified_tier(source)["tier"] in ("live", "fixture")


#: How a listed portal is known, best first (Q924, row 1377). ``live`` and ``fixture`` are this app's own reading
#: (:func:`verified_tier`); the other three say how research found the portal, and that this app never read it.
PORTAL_EVIDENCE: tuple[str, ...] = ("live", "fixture", "fetched", "search-verified", "none")


def portal_evidence(source: dict) -> dict:
    """Pure: ``{"basis": one of PORTAL_EVIDENCE, "as_of": its date or None}`` for one catalogue row."""
    app = verified_tier(source)
    if app["tier"] in ("live", "fixture"):
        return {"basis": app["tier"], "as_of": str(app["as_of"]) if app["as_of"] else None}
    block = source.get("verification")
    block = block if isinstance(block, dict) else {}
    status = str(block.get("status") or "").strip().lower()
    if status not in RESEARCH_VERIFIED_STATUSES:
        return {"basis": "none", "as_of": None}
    return {"basis": status, "as_of": str(block["retrieved_at"]) if block.get("retrieved_at") else None}


def source_for_url(url: str | None, catalog: dict | None = None) -> dict | None:
    """The catalogue row whose domain serves ``url``, or ``None``. Pure.

    Matched on the HOST, with a suffix match so ``www.legislation.gov.uk`` finds the
    ``legislation.gov.uk`` row. The match is on a DOT boundary — ``endswith("." + domain)``
    rather than ``endswith(domain)`` — because the loose form would make
    ``notlegislation.gov.uk`` resolve to the UK row and inherit its licence, which is
    precisely the claim this lookup exists to carry.
    """
    from urllib.parse import urlparse

    host = (urlparse(str(url or "")).hostname or "").strip().lower()
    if not host:
        return None
    cat = catalog if catalog is not None else load_legal_catalog()
    for source in cat["sources"]:
        domain = str(source.get("domain") or "").strip().lower()
        if domain and (host == domain or host.endswith("." + domain)):
            return source
    return None


def licence_for_url(url: str | None, catalog: dict | None = None) -> str:
    """The licence token a document served from ``url`` INHERITS (Q927).

    ``unknown`` when the source states none, which is almost all of them. The inheritance
    is a DEFAULT, not a finding: a document may carry its own licence and override this,
    and the reader says "licence not recorded" for the default rather than implying that
    anybody looked at that particular document's terms.
    """
    source = source_for_url(url, catalog)
    return str((source or {}).get("licence") or "unknown")


def registration_source_rows(catalog: dict) -> list[dict]:
    """Pure: the Source rows a catalog registers, with provenance applied.

    GENERATED entries (the parallel-research harvest) carry their own
    ``via:legal-generated`` provenance and — maintainer ruling 2026-07-17 —
    ENABLE BY DEFAULT like curated entries: the maintainer's review of the
    committed catalog file IS the vetting gate, and the end user never has to
    hand-enable sources ("everything background and automated"). Robots stays
    fail-closed and the bounded preflight verifies each domain automatically (a
    dead/robots-blocked lead gets an honest verdict, not a fetch).
    Runtime-DISCOVERED candidates (the discovery funnel) are a DIFFERENT channel
    and still register disabled.

    AMENDED 2026-09-07 (S2): this used to say "legal portals carry no rss_url so
    collect passes never fetch them" and that is no longer true of every row — the
    three rows whose OWN ``gazette_feed_verification`` records a fetched feed now
    contribute an ``rss_url`` (see :func:`feed_rss_url`), so a collect pass polls
    those three gazettes like any other feed. That is the point of the change; the
    claim is corrected here rather than left standing, because a stale safety
    sentence is read as a guarantee. Everything the sentence was protecting is
    unchanged and still applies to these three: the network consent gate, the
    kill switch, fail-closed robots and per-host politeness all sit on the one
    fetch path, and 222 of the 225 generated rows still carry no feed at all."""
    rows = []
    for s in catalog["sources"]:
        s = dict(s)
        if s.pop("_generated", False):
            s.setdefault("_provenance", "legal-generated")
        else:
            s.setdefault("_provenance", "legal")
        rss = feed_rss_url(s)
        if rss:
            s["rss_url"] = rss
        # Q919 (2026-09-18): a law authority's Source row carries `law`. The catalogue
        # keeps its own finer vocabulary -- `legal` vs `gazette` says something real
        # about the row -- so the mapping happens HERE, on the way to the Source, and
        # the file is not rewritten.
        s["source_type"] = source_type_for(s)
        rows.append(s)
    return rows


def registrable_documents(catalog: dict) -> list[dict]:
    """Pure: the documents a catalog may register as watched.

    A generated document qualifies only when its producing session actually
    verified it (verification.status fetched/search-verified) — an unverified
    ``lead`` is a maintainer decision, never silently watched."""
    out = []
    for d in catalog["documents"]:
        d = dict(d)
        if d.pop("_generated", False):
            status = (d.get("verification") or {}).get("status")
            if status not in RESEARCH_VERIFIED_STATUSES:
                continue
        out.append(d)
    return out


def seed_legal_sources(session: Session, path: Path | None = None) -> SeedResult:
    """Seed the legal/IP portals as Source rows (idempotent, by domain)."""
    from src.ingest.seed_sources import seed_sources

    return seed_sources(session, registration_source_rows(load_legal_catalog(path)))


def _doc_language(d: dict) -> str | None:
    """The document's stated language, defensively: the curated schema uses a
    singular ``language:`` string; a generated/harvested entry may instead carry
    a ``languages:`` list (several official-language versions) — take the first
    as the primary/default. Never fabricated: absent in both -> None."""
    lang = d.get("language")
    if lang:
        return lang
    langs = d.get("languages")
    if isinstance(langs, list) and langs:
        return langs[0]
    return None


def _previous_urls(d: dict) -> list[str]:
    """The addresses a catalogue document was registered under before, as the row states them.

    A store that registered the document under one of them keeps THAT row: it is the same act,
    so a second row would track it twice, and re-pointing the old row at the new address would
    make the next poll compare text read one way against text read another and record the
    difference as an amendment. Moving such a row is a migration with its own rules, not a
    side effect of registration. A malformed value is ignored rather than raised: this runs on
    the boot path."""
    raw = d.get("previous_urls")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [u.strip() for u in raw if isinstance(u, str) and u.strip()]


def format_move_targets(catalog: dict | None) -> dict[tuple[str, str], str]:
    """``(jurisdiction, previous_url) -> current_url`` for every row that names where it moved from (R753). Pure.

    The tracker asks this for a document still polled at an old address: the catalogue row
    that lists that address under ``previous_urls`` is where the document moves to, under
    R753's rule. An old address claimed by TWO rows maps nowhere, because which act it was
    is not something this table can decide, and a move is never made on a guess.
    """
    out: dict[tuple[str, str], str] = {}
    contested: set[tuple[str, str]] = set()
    for d in (catalog or {}).get("documents") or ():
        url = d.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        juris = law_jurisdiction(d.get("jurisdiction"))
        for old in _previous_urls(dict(d)):
            key = (juris, old)
            if old == url or key in contested:
                continue
            if key in out and out[key] != url:
                contested.add(key)
                del out[key]
                continue
            out[key] = url
    return out


def catalogue_document_countries(catalog: dict | None = None) -> dict[tuple[str, str], str]:
    """``(jurisdiction, url) -> country`` for every shipped document that states one, under its current address and every
    address it used to have, so a row registered at an old address is still recognised as the catalogue's.

    An unreadable catalogue answers empty: nothing is known to be shipped, and no document is claimed to be."""
    if catalog is None:
        try:
            catalog = load_legal_catalog()
        except Exception as exc:  # noqa: BLE001 - a list of tracked laws must still load when the catalogue file is broken
            _LOG.warning("law catalogue unreadable; no document recognised as shipped (%s)", type(exc).__name__)
            return {}
    out: dict[tuple[str, str], str] = {}
    for d in (catalog or {}).get("documents") or ():
        country, url = d.get("country"), d.get("url")
        if not country or not isinstance(url, str) or not url.strip():
            continue
        juris = law_jurisdiction(d.get("jurisdiction"))
        for address in (url.strip(), *_previous_urls(dict(d))):
            out.setdefault((juris, address), country)
    return out


def register_documents(
    session: Session, path: Path | None = None, generated_path: Path | None = None
) -> dict[str, int]:
    """Register the curated trackable legal documents (idempotent, by jurisdiction+url).

    A generated document registers only when its producing session actually verified
    it (verification.status fetched/search-verified) — an unverified ``lead`` is a
    maintainer decision, never silently watched (see ``registrable_documents``).

    S4b (the Cambodia fix): a document already registered BEFORE ``language``/
    ``country`` existed gets them healed here too — filled in ONLY while still
    NULL on the row, so this never clobbers a value set some other way. The
    ALREADY-INGESTED corpus Article (``src/law/corpus.py``) is healed in the
    SAME pass (track_document's own steady-state "unchanged" poll skips corpus
    re-sync entirely once a document has ``latest_text``, so waiting for "the
    next track pass" would never actually reach it).

    ``generated_path`` defaults to the real committed harvest file (byte-identical
    to the pre-S4b behaviour); tests pass an isolated/nonexistent path so a crafted
    fixture catalog is never silently merged with the real ~225-source harvest."""
    docs = registrable_documents(load_legal_catalog(path, generated_path))
    # Keyed through the same spelling the catalogue is read in: a row an older user catalogue registered as
    # ``gb`` or ``GB`` is the document the catalogue now calls ``uk``, not a second one.
    # Only the catalogue's own addresses, and no text: a library can hold thousands of collected laws (row 1367), and this runs at start.
    addresses = sorted({u for d in docs for u in (d["url"], *_previous_urls(d))})
    existing_rows: dict[tuple[str, str], LawDocument] = {}
    for i in range(0, len(addresses), 500):
        rows = session.query(LawDocument).options(defer(LawDocument.baseline_text), defer(LawDocument.latest_text))
        for known in rows.filter(LawDocument.url.in_(addresses[i : i + 500])):
            existing_rows[(law_jurisdiction(known.jurisdiction), known.url)] = known
    created = 0
    healed = 0
    relanguaged: list = []  # the corpus articles whose language was just set: their mentions carry the old one until re-indexed
    for d in docs:
        key = (d["jurisdiction"], d["url"])
        row = existing_rows.get(key)
        if row is None:
            # The same act under the address the catalogue USED to give it: that row IS this
            # document, so it is healed and kept, never joined by a second copy of the act.
            # It is deliberately not re-pointed either (see ``_previous_urls``).
            row = next(
                (existing_rows[(d["jurisdiction"], old)] for old in _previous_urls(d)
                 if (d["jurisdiction"], old) in existing_rows),
                None,
            )
        if row is not None:
            changed = False
            lang = _doc_language(d)
            if row.language is None and lang:
                row.language = lang
                changed = True
            if row.country is None and d.get("country"):
                row.country = d["country"]
                changed = True
            if changed:
                healed += 1
                # Self-review 2026-07-17: track_document's OWN steady-state
                # "unchanged" fast path skips corpus re-sync entirely once a
                # document already has latest_text (a deliberate perf
                # optimisation, src/law/track.py), so waiting for "the next
                # track pass" to heal the linked Article's language would in
                # practice never fire for an already-baselined, unchanged
                # document. Heal the Article directly, here, the moment the
                # document itself is healed.
                if row.language:
                    from src.database.models import Article
                    from src.law.corpus import law_article_key

                    art = (
                        session.query(Article)
                        .filter(Article.canonical_url == law_article_key(session, row))
                        .first()
                    )
                    if art is not None and art.language != row.language:
                        art.language = row.language
                        relanguaged.append(art)
            continue
        row = LawDocument(
            jurisdiction=d["jurisdiction"],
            title=d.get("title", d["url"]),
            url=d["url"],
            official_url=d.get("official_url"),
            category=d.get("category", "legislation"),
            consolidated=bool(d.get("consolidated", False)),
            watched=True,
            # The catalog's OWN asserted language/country (never guessed) — e.g. a
            # French-language Cambodian code, so its corpus Article gets the right
            # stoplist/keyword treatment. Absent in the catalog -> None, honestly (a
            # jurisdiction alone is never used to infer a language).
            language=_doc_language(d),
            country=d.get("country"),
        )
        session.add(row)
        existing_rows[key] = row
        created += 1
    if created or healed:
        session.commit()
    if relanguaged:
        _reindex_relanguaged(session, relanguaged)
    return {"created": created, "total": len(docs), "healed_language": healed}


def _reindex_relanguaged(session: Session, articles: list) -> None:
    """Re-stamp the mention language of the corpus articles whose language :func:`register_documents` just healed (0.5.1 item 39).

    The article's language is stamped onto its mentions when it is indexed, and this heal is the one that reaches an article the
    tracker no longer re-syncs, so without a re-index the article read one language and its mentions another. Runs after the
    registration has committed and never raises into it (this is a boot path): an article that fails to re-index is named in the
    log and keeps the old stamps, and nothing re-heals it by itself, because the document row now states the language."""
    from src.law.corpus import reindex_healed_article

    done = 0
    for art in articles:
        try:
            reindex_healed_article(session, art, bump=False)
            done += 1
        except Exception as exc:  # noqa: BLE001 - one article must not stop the registration, or the boot behind it
            session.rollback()
            log_failure(_LOG, f"re-index of a language-healed law article failed (article {getattr(art, 'id', None)})", exc, level=logging.WARNING)
    if done:
        from src.analytics.corpus_epoch import bump_corpus_epoch

        bump_corpus_epoch(session, reason="law_catalog_language_heal")
