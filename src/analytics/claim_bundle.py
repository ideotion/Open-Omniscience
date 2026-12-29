"""The Claim Workspace's step ⑥ -- the trail exported as a signed evidence bundle.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Gate row K of ``docs/product/RELEASE_0.5_GATE.md``, brief ``S05-11`` S2. The reader has
walked a claim through the corpus (:func:`src.analytics.claim_workspace.build_workspace`);
this writes that trail as ONE ZIP that someone else can check without this app:

* ``trail.json`` -- the trail exactly as the workspace drew it (steps ① to ⑤, the claim,
  the words searched, every count with its population);
* ``articles/<id>.json`` -- each article of the trail: its metadata, the SHA-256 of its
  stored text, and the text itself unless the reader left it out;
* ``sources.json`` -- the sources those articles came from;
* ``corroboration/<n>.json`` -- a weather slice for an offer of step ④, only when this
  machine ALREADY holds it (read from the local cache; building a bundle never fetches);
* ``ATTRIBUTION.md`` -- the licence lines that apply to these contents (Q1008 = a);
* ``WHAT-A-READER-CAN-SEE.md`` -- the §18 enumeration, measured against this bundle;
* ``README.md`` -- what this is, the plaintext disclosure, how to verify it;
* ``manifest.json`` -- every member above with its size and SHA-256, and a Merkle root
  over them; ``SIGNATURE.json`` -- the custody signer's signature over the manifest's
  canonical bytes, with the public identity that made it.

TWO REFUSALS, each load-bearing, and one line that used to be a third:

* **No verdict travels.** The bundle carries the trail, never a score; the walk of the
  payload's keys that guards the workspace also guards ``trail.json`` (tests).
* **OSM carries its credit (Q823 = a).** Every carried row names the table it came from,
  and the set becomes ``table:<name>`` signals for
  :func:`src.backup.attribution.attribution_dicts`; an OSM-derived one (a place pinned by
  the ``osm_*`` lane or the ``places`` gazetteer) adds OpenStreetMap's credit and the ODbL
  line to ``ATTRIBUTION.md``. Until the ruling that bundle was refused whole.
* **A bundle that cannot be verified is not a bundle.** The signature covers the manifest,
  the manifest covers every member by hash, and :func:`verify_trail_bundle` checks both
  plus that no member was added or removed. It needs no database and no network, and this
  module imports nothing at load time beyond the standard library, so
  ``scripts/verify_claim_trail.py`` runs without the app's database stack.

HOW NEAR-IDENTICAL TEXT WAS FOUND is stated in the manifest (``near_identical_method``). A bundle without it was made with
the earlier method (0.5.0 on, until the correction), whose step 2 joins and path counts can be wrong: the check still verifies it, because
the file is what was signed, and says so beside the result.

THE KEY, stated where it travels: the signer is this install's CUSTODY key (the one that
signs the chain-of-custody log), so a verified bundle proves which install made it -- and
the same public key on every bundle links every recipient's copy to that install.
``WHAT-A-READER-CAN-SEE.md`` says so; §18 asks for exactly that statement.
"""

from __future__ import annotations

import hashlib
import io
import json
import lzma
import struct
import zipfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any
from zlib import error as ZlibError

from src.utils.unique_json import (
    REPEATED_FIELD,
    RepeatedFieldError,
    gives_a_field_twice,
    loads_unique,
)

SCHEMA = "oo-claim-trail-1"
_HEX_DIGITS = frozenset("0123456789abcdef")
MANIFEST = "manifest.json"
SIGNATURE = "SIGNATURE.json"

#: Row 1033: what the verifier inflates, bounded before and while it reads. A ZIP of a few
#: hundred KiB can claim gigabytes once inflated, so the sizes the archive DECLARES are checked
#: before any member is read, and each read stops at its bound whatever the archive declared.
#: An honest bundle is far below all three: MAX_TRAIL (200) articles, each one JSON file.
#: Each article (or other) file, inflated.
MAX_MEMBER_INFLATED = 64 * 1024 * 1024
#: manifest.json and SIGNATURE.json, which are parsed whole.
MAX_JSON_INFLATED = 16 * 1024 * 1024
#: Every file of the bundle together, inflated.
MAX_TOTAL_INFLATED = 512 * 1024 * 1024
_READ_CHUNK = 1024 * 1024
#: Files in one bundle (an honest one holds at most MAX_TRAIL + a few), and the bytes of the archive's directory. Read
#: from the archive's last record BEFORE the ZIP reader builds one entry per listed file: a file of a few MB can list
#: millions of empty entries and fill memory before any size above is looked at.
MAX_ENTRIES = 1000
MAX_DIRECTORY_BYTES = MAX_ENTRIES * 512
#: What a damaged or unusual member can raise while it is inflated: the ZIP reader's own errors, a bad CRC, a broken
#: deflate or LZMA stream, an encrypted member, an unsupported method.
_READ_ERRORS = (zipfile.BadZipFile, OSError, EOFError, NotImplementedError, RuntimeError, ValueError, ZlibError,
                lzma.LZMAError)

DISCLOSURE = (
    "PLAINTEXT. Your corpus is encrypted at rest; this bundle is not. It carries the claim "
    "you checked, the trail your corpus holds about it and, unless you left it out, the full "
    "text of every article in that trail. Anyone who has the file can read all of it."
)

_METHOD = (
    "measured against the exact articles, sources and weather slices this bundle carries, "
    "on this corpus, at the moment it was written"
)


#: Said of a bundle that verifies but names no near-identical method: it was made before the method was corrected.
EARLIER_NEAR_IDENTICAL = (
    "Its near-identical text joins were made with the earlier method, which could join articles that share only a passage "
    "and miss real copies, so its path counts may be wrong. The signature shows only that the file has not changed. For a "
    "corrected trail, export it again."
)
#: Said of a bundle that verifies and names a method this version does not have (a later version's, or any text).
OTHER_NEAR_IDENTICAL = (
    "Its near-identical text joins were made with a method this version does not know, so its path counts may differ from "
    "what this version would find."
)


class TrailBundleError(ValueError):
    """The trail cannot be written as a bundle (nothing to carry)."""


def _json(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str, sort_keys=True)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _merkle(hashes: list[str]) -> str:
    from src.crypto.merkle_tree import compute_merkle_root

    return compute_merkle_root(hashes)


def _canonical(payload: dict) -> bytes:
    from src.custody.signing import canonical_bytes

    return canonical_bytes(payload)


def carried_tables(ws: dict) -> set[str]:
    """The corpus tables whose rows this trail carries, as named by the rows themselves.

    Articles and sources always; the place a weather offer is pinned to names where its
    coordinate came from (``coords_from``). An offer pinned by an OSM-derived table adds
    its name here, and that is what puts the OpenStreetMap line in ``ATTRIBUTION.md``.
    """
    tables = {"articles", "sources"}
    for op in (ws.get("corroboration") or {}).get("offers") or []:
        src = (op.get("coords_from") or "").strip()
        if src:
            tables.add(src)
    return tables


def _signals(tables: Iterable[str], sources: list[dict], weather_members: int) -> set[str]:
    from src.backup.attribution import files_signal, signals_from_sources, table_signal

    sig = {table_signal(t) for t in tables}
    sig |= signals_from_sources(sources)
    if weather_members:
        sig.add(files_signal("weather_context"))
    return sig


def trail_privacy(session, ws: dict, article_ids: list[int], *, full_text: bool,
                  identity: Callable[[], dict], weather_members: int, n_sources: int) -> dict:
    """The §18 enumeration for ONE trail bundle, in the bulletin's shape so the same
    renderer writes it. Every count is over what this bundle carries. ``identity`` is asked
    for after the last read of the library (row 1525)."""
    from src.bulletin.privacy import (
        _CAVEAT,
        LOCAL_IMPORT_DOMAINS,
        SYNTHETIC_SCHEMES,
        _count_and_examples,
        _item,
    )
    from src.database.models import Article, Source

    items: list[dict] = [
        _item(
            "claim_and_query",
            "The claim you checked and the words searched for it.",
            "They say what you were looking into, in your own words -- often the most "
            "revealing line in the file.",
            present=True,
            basis="trail.json and README.md carry the claim and the query verbatim",
        ),
        _item(
            "source_names_and_domains",
            "The names and domains of the sources in the trail.",
            "Together they are part of your reading list: which publications, in which "
            "countries, in which languages.",
            present=n_sources > 0,
            basis="sources.json carries every source an article of the trail came from",
            n=n_sources,
        ),
        _item(
            "article_ids_and_corpus_totals",
            "This install's own article numbers, and how many articles matched the claim.",
            "The ids mean nothing on another machine; the match count is a lower bound on "
            "how much your corpus holds on the subject.",
            present=True,
            basis="one file per article, named by this install's own id; trail.json "
                  "carries the number of matches, and how many of these articles were stored before the app read "
                  "every link of a page",
            n=len(article_ids),
        ),
    ]
    n_news, ex_news = _count_and_examples(
        session, article_ids, Source.domain.in_(LOCAL_IMPORT_DOMAINS), Article.title,
        join_source=True,
    )
    items.append(_item(
        "newsletter_subject_lines",
        "The subject lines of newsletters imported from local mail.",
        "A subject line names a subscription, which no web source reveals.",
        present=n_news > 0,
        basis="articles of the trail whose source is a local .eml or mailbox import; their "
              "titles are the subject lines",
        n=n_news,
        examples=ex_news,
    ))
    clauses = [Article.url.startswith(s) for s in SYNTHETIC_SCHEMES]
    where = clauses[0]
    for extra in clauses[1:]:
        where = where | extra
    n_syn, ex_syn = _count_and_examples(session, article_ids, where, Article.url)
    items.append(_item(
        "synthetic_uris",
        "Addresses this app minted for things it did not fetch from the web.",
        "They say which verticals this install runs, a fact about your setup.",
        present=n_syn > 0,
        basis="article URLs whose scheme this app mints "
              f"({', '.join(SYNTHETIC_SCHEMES)}); a floor, as in the bulletin's list",
        n=n_syn,
        examples=ex_syn,
    ))
    items.append(_item(
        "signing_key",
        "The public key of this install's custody signer.",
        "It proves this install made the bundle, and the same key on every bundle you send "
        "links every recipient's copy to the same install. That is the price of a signature "
        "that proves provenance; a fresh key per bundle would prove only that the file was "
        "not changed.",
        present=True,
        basis="SIGNATURE.json carries the signer's public identity beside the signature",
        examples=[str(identity().get("ed25519_pub") or "")[:16] + "…"],
    ))
    items.append(_item(
        "weather_points_and_windows",
        "The points and date windows of the weather slices carried.",
        "A point and a window say which place and period you were looking into.",
        present=weather_members > 0,
        basis="corroboration/ carries only slices this machine already held; none are "
              "fetched to write the bundle",
        n=weather_members,
    ))
    items.append(_item(
        "timestamps_and_timezone",
        "When the bundle was written, and when each article was published.",
        "A generation time narrows when you were working on this.",
        present=True,
        basis="manifest.json carries generated_at; every article file carries its dates",
    ))
    items.append(_item(
        "publisher_full_text",
        "The full stored text of articles you did not write.",
        "A file that travels carries someone else's words in full. Whether that is yours to "
        "pass on depends on each publisher's terms; this app says the text is there and "
        "does not answer that.",
        present=bool(full_text),
        basis=("each article file carries its whole stored text" if full_text
               else "left out by you: each article file carries its metadata and the SHA-256 "
                    "of its text, not the text"),
        n=len(article_ids) if full_text else None,
    ))
    return {
        "schema": "oo-claim-trail-privacy-1",
        "kind": "claim trail bundle",
        "items": items,
        "items_total": len(items),
        "unmeasured": [],
        "unmeasured_count": 0,
        "articles_measured": len(article_ids),
        "method": _METHOD,
        "caveat": _CAVEAT,
    }


def _readme(ws: dict, *, generated_at: str, full_text: bool, n_articles: int,
            weather_members: int, library_read: dict | None = None) -> str:
    from src.analytics.link_reading import note
    from src.reporting.signed_read import as_of_words

    q = ws.get("query") or {}
    related = ws.get("related") or {}
    out = [
        "# Claim trail",
        "",
        f"> {DISCLOSURE}",
        "",
        "## The claim",
        "",
        "> " + str(ws.get("claim") or "").replace("\n", "\n> "),
        "",
        f"Words searched: `{q.get('text') or ''}`"
        + (" (taken from the claim)" if q.get("derived") else " (typed by the reader)"),
        "",
        "## What this is",
        "",
        "An evidence TRAIL, never a verdict: what one corpus held about this claim when the "
        "bundle was written, and how those articles connect. Nothing in it scores the claim, "
        "and no model wrote any of it.",
        "",
        f"- Written: {generated_at} (UTC).",
        *([f"- Library read at: {as_of}; every article here is from that one state of it."]
          if (as_of := as_of_words(library_read)) is not None else []),
        f"- Articles matched: {related.get('total')}; read for this trail: {n_articles}.",
        f"- Full text of each article: {'included' if full_text else 'left out (metadata and SHA-256 only)'}.",
        f"- Weather slices carried: {weather_members} (only slices this machine already held).",
        *([f"- Links these articles share may be missing. {said}"]
          if (said := note((ws.get("independence") or {}).get("link_reading"))) else []),
        "",
        "## What is in the file",
        "",
        "- `trail.json`: the trail as the workspace drew it, steps 1 to 5.",
        "- `articles/<id>.json`: each article of the trail.",
        "- `sources.json`: the sources those articles came from.",
        "- `corroboration/`: weather slices for step 4's offers, if any were held.",
        "- `ATTRIBUTION.md`: the licence lines that apply to these contents.",
        "- `WHAT-A-READER-CAN-SEE.md`: what someone holding this file can learn from it.",
        "- `manifest.json`: every file above with its SHA-256, and a Merkle root over them.",
        "- `SIGNATURE.json`: the signature over the manifest, and the key that made it.",
        "",
        "## How to verify it",
        "",
        "1. Every member's SHA-256 must equal the one `manifest.json` lists, no member may be "
        "missing, and nothing else may be in the ZIP besides the manifest and the signature.",
        "2. The signature in `SIGNATURE.json` must verify over the manifest's canonical bytes "
        "(JSON with sorted keys and no spaces).",
        "3. To prove WHO made it, compare the public key in `SIGNATURE.json` with the one the "
        "sender gave you some other way. A valid signature alone proves only that the key "
        "holder made it.",
        "",
        "`python scripts/verify_claim_trail.py <file.zip>` does all three offline.",
        "",
    ]
    return "\n".join(out)


def _article_record(art, source_domain: str | None, *, full_text: bool) -> dict:
    from src.utils.publish_day import shown_moment  # not at load time: see the module docstring

    content = art.get_content() or ""
    rec = {
        "id": int(art.id),
        "title": art.title,
        "url": art.url,
        "canonical_url": art.canonical_url,
        "source_id": int(art.source_id) if art.source_id is not None else None,
        "source": source_domain,
        "published_at": shown_moment(art.published_at),
        "created_at": art.created_at.isoformat() if art.created_at else None,
        "language": art.language,
        "detected_language": art.detected_language,
        "author": art.author,
        "word_count": art.word_count,
        "stored_hash": art.hash,
        "content_sha256": _sha(content.encode("utf-8")),
        "content_included": bool(full_text),
    }
    if full_text:
        rec["content"] = content
    return rec


#: Row 1085 (R1041): what a bundle says of an article whose keywords, dates, places or people an import carried because a sample
#: of its group matched, not because this install analysed it.
SAMPLE_CHECKED_NOTE = "analysis checked by sample, not confirmed"


def sample_checked_ids(session, ids: Iterable[int]) -> set[int]:
    """The ids among ``ids`` whose analysis an import carried by a sample (``article_sample_checks``); empty on a store without it."""
    from sqlalchemy import text

    from src.analytics.sample_confirm import LIVE_MARK_SQL

    wanted = sorted({int(i) for i in ids})
    out: set[int] = set()
    if not session.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'article_sample_checks'")).first():
        return out  # a store made before the table marks nothing
    for i in range(0, len(wanted), 500):
        chunk = wanted[i:i + 500]
        out |= {
            int(r[0]) for r in session.execute(text(
                f"SELECT DISTINCT m.article_id FROM article_sample_checks m WHERE m.article_id IN ({','.join(str(x) for x in chunk)})"  # noqa: S608  # nosec B608 # ints and a module constant only
                f" AND {LIVE_MARK_SQL}"
            ))
        }
    return out


#: Row 1525: what a trail with any weather offer says of them in ``library_read.read_separately``.
WEATHER_APART = "the weather slices held on this machine, or that none is (read apart from the articles)"


def build_trail_bundle(session, ws: dict, *, full_text: bool = True, signer=None,
                       now: datetime | None = None, library_read: dict | None = None,
                       before_signing: Callable[[], None] | None = None) -> tuple[bytes, dict]:
    """Write the trail ``ws`` as a signed ZIP. Returns ``(zip_bytes, report)``.

    Built in memory: a trail is bounded (``MAX_TRAIL`` articles), and a bundle that never
    touches the disk cannot be left half-written. Raises :class:`TrailBundleError` when
    there is nothing to carry. ``library_read`` (row 1525): the moment the trail and its articles were read at
    (``src.reporting.signed_read``), signed in the manifest and said in the README. ``before_signing`` is called after the last read of
    the library and before the custody key is looked for, so a refusal there leaves no new key.
    """
    from src.backup.attribution import attribution_dicts
    from src.bulletin.evidence import _attribution_markdown
    from src.bulletin.privacy import privacy_markdown
    from src.database.models import Article, Source
    from src.database.stand_in import not_a_stand_in_article
    from src.weather.openmeteo import read_cached_slice

    article_ids = [int(a["id"]) for a in (ws.get("related") or {}).get("articles") or []]
    if not article_ids:
        raise TrailBundleError("the trail holds no article, so there is nothing to export")

    # The seam first: a refused bundle reads nothing it would have carried.
    # Each slice is read once, here, and the trail says of it what this read found: the trail was built a moment before, and
    # the two would otherwise contradict each other in one signed file (row 1525).
    weather: list[tuple[dict, dict]] = []
    offers: list[dict] = []
    for op in (ws.get("corroboration") or {}).get("offers") or []:
        url = op.get("request_url")
        held = read_cached_slice(url) if url else None
        op = {**op, "cached": held is not None}
        offers.append(op)
        if held is not None:
            weather.append((op, held))
    if offers:
        ws = {**ws, "corroboration": {**ws["corroboration"], "offers": offers}}

    # Whether an article without a link is worth a word depends, on screen, on the rest of the library. A file says it of its
    # own articles alone, so that it tells nothing about the others.
    ind = ws.get("independence") or {}
    if reading := ind.get("link_reading"):
        ws = {**ws, "independence": {**ind, "link_reading": {**reading, "say": reading["read_before"] + reading["no_link"] > 0}}}

    rows = (
        session.query(Article, Source)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(Article.id.in_(article_ids), not_a_stand_in_article())  # a repair's stand-in is never carried, whatever ids it is handed
        .all()
    )
    by_id = {int(a.id): (a, s) for a, s in rows}
    sources: dict[int, dict] = {}
    for _a, s in rows:
        if s is not None:
            sources[int(s.id)] = {
                "id": int(s.id), "name": s.name, "domain": s.domain, "country": s.country,
                "language": s.language, "source_type": s.source_type,
            }
    src_rows = [sources[k] for k in sorted(sources)]
    attribution = attribution_dicts(_signals(carried_tables(ws), src_rows, len(weather)))

    identity: dict = {}

    def find_signer() -> dict:
        """The signer's public identity, asked for once everything has been read; an install's first key is made here."""
        nonlocal signer, identity
        if before_signing is not None:
            before_signing()
        if signer is None:
            from src.custody.settings import load_settings
            from src.custody.signing import HybridSigner

            signer = HybridSigner(use_pqc=load_settings().pqc_enabled)
        identity = signer.public_identity().to_dict()
        return identity

    generated_at = (now or datetime.now(UTC)).isoformat()

    members: list[dict] = []
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:

        def add(name: str, text: str) -> None:
            data = text.encode("utf-8")
            zf.writestr(name, data)
            members.append({"name": name, "bytes": len(data), "sha256": _sha(data)})

        present = [aid for aid in article_ids if aid in by_id]
        # Row 1085 (R1041): an article whose analysis an import carried by a sample is never signed as confirmed; its record says so.
        sampled = sample_checked_ids(session, present)
        add("README.md", _readme(ws, generated_at=generated_at, full_text=full_text,
                                 n_articles=len(present), weather_members=len(weather), library_read=library_read))
        add("trail.json", _json(ws))
        for aid in present:
            a, s = by_id[aid]
            record = _article_record(a, s.domain if s is not None else None, full_text=full_text)
            if aid in sampled:
                record["analysis"] = SAMPLE_CHECKED_NOTE
            add(f"articles/{aid}.json", _json(record))
        add("sources.json", _json(src_rows))
        for n, (op, held) in enumerate(weather, start=1):
            add(f"corroboration/{n}.json", _json({"offer": op, "slice": held}))
        add("ATTRIBUTION.md", _attribution_markdown(attribution))
        add("WHAT-A-READER-CAN-SEE.md", privacy_markdown(trail_privacy(
            session, ws, present, full_text=full_text, identity=find_signer,
            weather_members=len(weather), n_sources=len(src_rows))))

        manifest = {
            "schema": SCHEMA,
            "generated_at": generated_at,
            "claim": ws.get("claim"),
            "articles": len(present),
            "full_text": bool(full_text),
            "weather_slices": len(weather),
            "disclosure": DISCLOSURE,
            "near_identical_method": (ws.get("independence") or {}).get("near_identical_method"),
            "attribution": attribution,
            # Row 1525: one state of the library; whether a weather slice is held, and the slice, are read beside it
            **({"library_read": {**library_read, **({"read_separately": [WEATHER_APART]} if offers else {})}}
               if library_read is not None else {}),
            "members": members,
            "merkle_root": _merkle([m["sha256"] for m in members]),
            # Row 1085: how many of the articles' analysis is checked by sample, not confirmed (absent when none is).
            **({"analysis_checked_by_sample": len(sampled), "analysis_checked_by_sample_note": SAMPLE_CHECKED_NOTE} if sampled else {}),
            "note": (
                "manifest.json and SIGNATURE.json are not listed in members: a file cannot "
                "carry its own hash, and the signature is made over this manifest"
            ),
        }
        zf.writestr(MANIFEST, _json(manifest))
        signature = signer.sign(_canonical(manifest))
        zf.writestr(SIGNATURE, _json({
            "signed": "the canonical bytes of manifest.json (sorted keys, no spaces)",
            "signature": signature,
            "identity": identity,
        }))

    data = buf.getvalue()
    stamp = generated_at[:10].replace("-", "")
    digest = _sha(str(ws.get("claim") or "").encode("utf-8"))[:8]
    return data, {
        "filename": f"{stamp}-claim-trail-{digest}.zip",
        "bytes": len(data),
        "articles": len(present),
        "full_text": bool(full_text),
        "weather_slices": len(weather),
        "members": [m["name"] for m in members] + [MANIFEST, SIGNATURE],
        "attribution": attribution,
        "algorithm": signature.get("algorithm"),
        "identity": identity,
        "merkle_root": manifest["merkle_root"],
        "disclosure": DISCLOSURE,
        **({"analysis_checked_by_sample": len(sampled)} if sampled else {}),
    }


def _directory_too_large(data: bytes) -> bool:
    """Row 1033: does the archive's end record list more files, or a larger directory, than any trail bundle has?

    Read before the ZIP reader builds one entry per listed file. Every end record the reader could take is looked at
    (the one in the last 22 bytes, which it tries first, and the last signature before a comment), and an archive in
    ZIP64 form is refused outright: no trail bundle needs it (it comes in past 65535 files or 4 GiB), and its records
    can be placed so that the small counts above disagree with the ones the reader uses. An archive with no end record
    is left to the ZIP reader, which refuses it."""
    sig = b"PK\x05\x06"
    found: set[int] = set()
    if len(data) >= 22 and data[-22:-18] == sig:
        found.add(len(data) - 22)
    lo = max(0, len(data) - 22 - 65535)
    at = data.rfind(sig, lo)
    while at >= 0 and len(data) - at < 22:  # a signature inside the record's own fields: look before it
        at = data.rfind(sig, lo, at)
    if at >= 0:
        found.add(at)
    for pos in found:
        if pos >= 20 and data[pos - 20:pos - 16] == b"PK\x06\x07":
            return True
        _sig, _disk, _cd_disk, _n_here, n_total, cd_size, _cd_off, _cl = struct.unpack("<IHHHHIIH", data[pos:pos + 22])
        if n_total > MAX_ENTRIES or cd_size > MAX_DIRECTORY_BYTES:
            return True
    return False


class _TooLarge(Exception):
    """A member read past its bound, or past what is left of the bundle's total."""


def _read_bounded(zf: zipfile.ZipFile, name: str, cap: int, budget: list[int], digest) -> bytes:
    """Read one member, stopping at ``cap`` bytes or at what is left of the shared ``budget``,
    whatever size the archive declared. With ``digest`` the bytes are hashed as they come and
    not kept (an article file is never held whole); without it they are returned."""
    kept: list[bytes] = []
    got = 0
    with zf.open(name) as fh:
        while True:
            chunk = fh.read(_READ_CHUNK)
            if not chunk:
                break
            got += len(chunk)
            budget[0] -= len(chunk)
            if got > cap:
                raise _TooLarge
            if budget[0] < 0:
                raise _TooLarge
            if digest is None:
                kept.append(chunk)
            else:
                digest.update(chunk)
    return b"".join(kept)


def verify_trail_bundle(data: bytes, *, pinned: dict | None = None) -> dict:
    """Check a trail bundle offline.

    Returns ``{verified, problems, issues, notes, near_identical, signature, key_checked, identity, members}``:
    ``problems`` are ``{code, member?, detail?}`` rows a page can word in its own language;
    ``issues`` are the same, as English lines, for the command-line verifier.

    Also ``near_identical``, for a bundle that verifies (``None`` otherwise): how the trail's near-identical text was found,
    read from the signed manifest. ``this_version``, ``earlier`` (the manifest names no method) or ``other`` (a method this
    version does not know). ``notes`` says the last two as English lines.

    ``pinned`` is the signer's public identity as the recipient knows it from elsewhere;
    without it the signature is checked against the key the bundle carries, which proves
    the file was not changed since that key signed it, not who holds the key -- and the
    result says which of the two was checked.
    """
    from src.custody.signing import PublicIdentity, verify

    problems: list[dict] = []
    made: dict = {}

    def out(identity=None, members=0, reason=None, signed_with=None):
        return {
            "verified": not problems,
            "problems": problems,
            "issues": [_issue_line(p) for p in problems],
            "near_identical": None,
            "notes": [],
            **(made if not problems else {}),
            "signature": reason,
            "key_checked": "pinned" if pinned else "the key the bundle carries",
            "identity": identity,
            # row 1228: the keys the signature itself carries (what the check used); ``identity`` is SIGNATURE.json's
            # own unsigned statement, never shown as the checked signer
            "signed_with": signed_with or {},
            "members": members,
        }

    if _directory_too_large(data):
        problems.append({"code": "too_many_files"})
        return out()
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except _READ_ERRORS:
        problems.append({"code": "not_zip"})
        return out()
    with zf:
        # Row 1033: refuse before reading anything a member the archive holds twice (a
        # reader would see only one of the two) and any size past the bounds above.
        infos = zf.infolist()
        if len(infos) > MAX_ENTRIES:  # the end record understated the directory: still refused
            problems.append({"code": "too_many_files"})
            return out()
        seen: set[str] = set()
        total = 0
        for info in infos:
            if info.filename in seen:
                problems.append({"code": "duplicate_entry", "member": info.filename})
                return out()
            seen.add(info.filename)
            cap = MAX_JSON_INFLATED if info.filename in (MANIFEST, SIGNATURE) else MAX_MEMBER_INFLATED
            if info.file_size > cap:
                problems.append({"code": "too_large", "member": info.filename})
                return out()
            total += info.file_size
        if total > MAX_TOTAL_INFLATED:
            problems.append({"code": "too_large_total"})
            return out()
        names = seen
        if MANIFEST not in names or SIGNATURE not in names:
            problems.append({"code": "no_manifest"})
            return out()
        budget = [MAX_TOTAL_INFLATED]
        reading = MANIFEST
        try:
            manifest = loads_unique(_read_bounded(zf, MANIFEST, MAX_JSON_INFLATED, budget, None))
            reading = SIGNATURE
            sig_doc = loads_unique(_read_bounded(zf, SIGNATURE, MAX_JSON_INFLATED, budget, None))
        except _TooLarge:
            problems.append({"code": "too_large", "member": reading})
            return out()
        except RepeatedFieldError:  # row 1489: before _READ_ERRORS, whose ValueError it is
            problems.append({"code": "repeated_field", "member": reading})
            return out()
        except _READ_ERRORS:
            problems.append({"code": "unreadable_manifest"})
            return out()
        listed = manifest.get("members") if isinstance(manifest, dict) else None
        if not isinstance(manifest, dict) or not isinstance(sig_doc, dict) or not isinstance(listed or [], list) or not all(
                isinstance(m, dict) and isinstance(m.get("name"), str) for m in listed or []):
            problems.append({"code": "unreadable_manifest"})
            return out()
        listed = listed or []
        if manifest.get("schema") != SCHEMA:
            problems.append({"code": "unknown_schema", "detail": str(manifest.get("schema"))})
        listed_names: set[str] = set()
        for m in listed:
            if m["name"] in listed_names:
                # Row 1033: a name listed twice is refused, never checked once and counted twice.
                problems.append({"code": "listed_twice", "member": m["name"]})
                return out()
            listed_names.add(m["name"])
        for m in sorted(listed, key=lambda m: m["name"]):
            name = m["name"]
            if name not in names:
                problems.append({"code": "member_missing", "member": name})
                continue
            digest = hashlib.sha256()
            try:
                _read_bounded(zf, name, MAX_MEMBER_INFLATED, budget, digest)
            except _TooLarge:
                problems.append({"code": "too_large", "member": name})
                return out()
            except _READ_ERRORS:
                problems.append({"code": "member_unreadable", "member": name})
                continue
            if digest.hexdigest() != m.get("sha256"):
                problems.append({"code": "member_altered", "member": name})
        for extra in sorted(names - listed_names - {MANIFEST, SIGNATURE}):
            problems.append({"code": "member_extra", "member": extra})
        # row 1227 (security read): a listed digest that is not 64 hex digits (a lone surrogate cannot even be encoded)
        # makes the Merkle root unreadable: a named mismatch, never a crash before the verdict
        hex_digests = all(isinstance(m.get("sha256"), str) and len(m["sha256"]) == 64
                          and set(m["sha256"]) <= _HEX_DIGITS for m in listed)
        if not hex_digests or _merkle([m.get("sha256") for m in listed]) != manifest.get("merkle_root"):
            problems.append({"code": "merkle_mismatch"})
        identity = sig_doc.get("identity") or {}
        if gives_a_field_twice(sig_doc, identity, sig_doc.get("signature")):  # row 1489: nothing signs this member
            problems.append({"code": "repeated_field", "member": SIGNATURE})
            return out()
        if not isinstance(identity, dict):
            identity = {}
        key = dict(identity)
        if pinned:
            key["ed25519_pub"] = pinned.get("ed25519_pub", "")
            # A recipient usually holds the short classical key only. Pinning it is enough
            # to prove provenance: a hybrid signature verifies only when BOTH halves do.
            if pinned.get("ml_dsa_pub"):
                key["ml_dsa_variant"] = pinned.get("ml_dsa_variant")
                key["ml_dsa_pub"] = pinned["ml_dsa_pub"]
        try:
            ok, reason = verify(
                sig_doc.get("signature") or {}, _canonical(manifest),
                pinned=PublicIdentity(
                    ed25519_pub=key.get("ed25519_pub", ""),
                    ml_dsa_variant=key.get("ml_dsa_variant"),
                    ml_dsa_pub=key.get("ml_dsa_pub"),
                ),
            )
        except (AttributeError, TypeError, ValueError, KeyError):
            # Row 1033: a signature or manifest of the wrong shape (a list where an object belongs, text that cannot be
            # written as UTF-8) is a refusal, never a crash.
            ok, reason = False, "the signature file or the manifest is malformed"
        if not ok:
            problems.append({"code": "signature", "detail": reason})
        made.update(_near_identical(manifest))
    return out(identity, len(listed), reason, _signed_with(sig_doc.get("signature")))


def _near_identical(manifest: dict) -> dict:
    """Which near-identical method made a verified bundle's trail, and the line that says so when it is not this version's."""
    from src.signals.near_dup import NEAR_DUP_METHOD

    name = manifest.get("near_identical_method")
    if name == NEAR_DUP_METHOD:
        return {"near_identical": "this_version", "notes": []}
    if name is None:
        return {"near_identical": "earlier", "notes": [EARLIER_NEAR_IDENTICAL]}
    # The name is the signer's own text, so it is never shown inside this app's sentence.
    return {"near_identical": "other", "notes": [OTHER_NEAR_IDENTICAL]}


def _signed_with(sig: object) -> dict:
    """Row 1228: the Ed25519 key and the ML-DSA variant a signature itself carries, each only when it has the shape a
    signature has (a bundle is untrusted input: never a crash, never a value of another type)."""
    if not isinstance(sig, dict):
        return {}
    ed, ml = sig.get("ed25519"), sig.get("ml_dsa")
    ed_pub = ed.get("pub") if isinstance(ed, dict) else None
    variant = ml.get("variant") if sig.get("algorithm") == "hybrid" and isinstance(ml, dict) else None
    return {"ed25519_pub": ed_pub if isinstance(ed_pub, str) else None,
            "ml_dsa_variant": variant if isinstance(variant, str) else None}


_ISSUE_LINES = {
    "not_zip": "not a ZIP file",
    "no_manifest": "manifest.json or SIGNATURE.json is missing",
    "unreadable_manifest": "manifest.json or SIGNATURE.json is not valid JSON",
    "repeated_field": "{member}: " + REPEATED_FIELD,
    "unknown_schema": "unknown schema {detail!r}",
    "member_missing": "member missing: {member}",
    "member_altered": "member altered: {member}",
    "member_extra": "member not in the manifest: {member}",
    "member_unreadable": "member cannot be read: {member}",
    "duplicate_entry": "the archive holds two files named {member}",
    "listed_twice": "the manifest lists {member} twice",
    "too_large": "a file is too large to be part of a trail bundle: {member}",
    "too_large_total": "the files together are too large to be a trail bundle",
    "too_many_files": "the archive lists more files than any trail bundle holds",
    "merkle_mismatch": "the Merkle root does not match the members listed",
    "signature": "signature: {detail}",
}


def _issue_line(problem: dict) -> str:
    return _ISSUE_LINES[problem["code"]].format(
        member=problem.get("member"), detail=problem.get("detail"))
