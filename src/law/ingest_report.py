"""
Law-ingest reliability — did the fixes actually reach this install's data?

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Ruling 34c (field feedback 2026-08-07) asked for a diagnostic that re-parses STORED law
copies offline. Investigating what there is to re-parse turned up something more useful
to report first.

The 2026-08-07 law fixes are all SELF-HEALING, and none of them is VISIBLE:

* the boilerplate strip re-reads a tracked document's own baseline on the next poll
  (``track.check_document`` detects that the extractor changed rather than the law, and
  re-baselines without inventing an amendment);
* ``corpus.upsert_law_corpus_article`` clears a publication date that was really a poll
  date, on the next sync.

Both are correct, and both happen quietly, on a schedule, only for documents whose fetch
succeeds. So on any given install the honest questions — *has the strip re-read actually
reached all 23 documents? is any of them still carrying a capture date as its publication
date?* — had no answer anywhere. A fix nobody can confirm is indistinguishable from a fix
that never ran, and the documents most likely to be missed are exactly the ones whose
portal is unreachable.

This reports that, from stored data, with no network and no heuristics:

* ``re_extracted`` — read from the status the tracker itself wrote. Exact, and TRANSIENT:
  the tracker writes "re-read with ..." on the one poll that re-baselines a document
  through the strip stage, and the next poll of the same unchanged document overwrites it
  with "unchanged". So it counts documents whose LAST poll was that re-read, never the
  documents still to heal, and on a healed install it falls back toward zero.
* ``last_status_mix`` — what each document's last check recorded, through the ONE
  classifier the Law tab and the coverage report already use (``src.api.law._verdict_of``).
  Each per-document row carries that verdict and its ``last_checked_at`` (UTC). They say
  which documents' LAST check stored no fresh body (an error, a deferral, a robots
  refusal, an empty extraction, no check at all) and when each was last attempted, and
  that is all: a re-read leaves no lasting trace (the status that names it is overwritten
  by the next poll, and no revision is written), so a document that healed in August and
  has failed since November reads the same as one that has failed since before the strip
  shipped. Such a verdict marks a CANDIDATE for still holding pre-strip text, never proof.
* ``stored_publication_date`` — a law corpus article still carrying ``published_at``.
  Exact, and expected to be zero once each document has synced once.
* ``chrome_residue`` — chrome text that survived into the stored body.

THE RESIDUE FIELD IS NOT A PRE-STRIP DETECTOR, and must not be read as one. The strip
stage removes what the markup DECLARES to be chrome and deliberately leaves the rest: a
bare skip link and a language switch outside any landmark carry no declaration, and
``tests/test_boilerplate_strip.py`` pins that limit on purpose, because the alternative
is a text heuristic that would also eat an Act's section headings. Residue is therefore
EXPECTED after a correct strip. What it gives a reader is the measure of the stated
limit — how much undeclared chrome is actually in the corpus — not a verdict on whether
the strip ran.

The marker vocabulary is a FLOOR, not a census: it lists chrome this project has actually
observed, so a count of zero means "none of these", never "no chrome". Widening it is the
one move that could start matching real statute text, so it stays deliberately narrow and
the number stays a floor.

THE STRUCTURED HALF (ruling 34c). The XML an adapter reads is not kept, only its articles and
sections (law.db), so there is nothing to re-parse offline. The section counts what the adapters
captured here and runs each one against its own bundled file (row 1378: it used to answer a
fixed 0 and name one adapter of two).

Read-only and network-free by construction: it opens no socket, and every field is read
from the database or computed from a bundled fixture.
"""

from __future__ import annotations

from sqlalchemy.orm import Session, defer

from src.database.models import Article, LawDocument, LawRevision
from src.law.track import COUNTED_DIFF_NOTE, COUNTED_NOTES, law_reorder_kind
from src.monitoring.secret_scrub import record_text
from src.services.boilerplate import BOILERPLATE_STRIP_VERSION

# Chrome this project has actually seen survive into a stored legal document (maintainer
# field report 2026-08-07, the Data Protection Act specimen). Deliberately narrow: every
# addition is a chance to match real statute text, and a false positive here would send a
# reader hunting a defect that is not there.
CHROME_MARKERS: tuple[str, ...] = (
    "Skip to main content",
    "Cymraeg",
    "Search Legislation",
    "All UK Legislation",
    "UK Private and Personal Acts",
    "Advanced Search",
    "Cookies on",
    "Change your cookie settings",
)

# The tracker writes this prefix when it re-reads a baseline through the strip stage.
_RE_EXTRACT_PREFIX = "re-read with"

_MAX_LISTED = 200  # bounded output; the totals are always exact

#: A recorded revision whose size moved by at most this many characters against the previous
#: revision (``delta_bytes`` is a length in characters, whatever its name). Field data
#: (2026-11-08, five legislation.gov.uk documents) showed every poll ending in "changed (+0
#: bytes)" or "(+1 bytes)": a new revision each time, for a text whose size did not move. A
#: real amendment can be that small too, so this is a COUNT and an excerpt for a reader to
#: judge, never a verdict and never a filter on what the tracker records.
SMALL_REVISION_CHARS = 16

#: The latest small revision's stored diff is quoted up to this many characters, so the
#: next field report shows WHAT changed (a counter, a date, a token in the page chrome)
#: without a live fetch. Law text is public; the cap keeps the report bounded.
_SMALL_DIFF_EXCERPT_CHARS = 600


def _residue_in(text: str | None) -> list[str]:
    if not text:
        return []
    return [m for m in CHROME_MARKERS if m in text]


def law_ingest_report(session: Session) -> dict:
    """Counts + per-document facts, no score. See the module docstring for the caveats."""
    from src.database.country_form import order_key

    # The documents the tracker watches. A country's collected laws (row 1367) are counted beside them, not read here: thousands of
    # full texts would not fit in the memory of a small machine, nor in this report.
    listed = session.query(LawDocument).options(defer(LawDocument.baseline_text), defer(LawDocument.latest_text))
    docs = sorted(listed.filter(LawDocument.watched.is_(True)), key=lambda d: order_key(d.jurisdiction, d.id))
    not_watched = session.query(LawDocument.id).filter(LawDocument.watched.isnot(True)).count()

    # One query for the law corpus articles, keyed by canonical URL, rather than one per
    # document: the article rows carry full text, and pulling them one at a time is the
    # per-row codec cost this codebase has been bitten by before.
    from src.law.corpus import law_article_key

    urls = {law_article_key(session, d): d.id for d in docs}
    dated: dict[int, object] = {}
    if urls:
        rows = (
            session.query(Article.canonical_url, Article.published_at)
            .filter(Article.canonical_url.in_(list(urls)))
            .filter(Article.published_at.isnot(None))
            .all()
        )
        for url, published in rows:
            dated[urls[url]] = published

    # Revision counts per document in one grouped query; the newest small revision's diff
    # is read only for the documents that have one (bounded by the per-document cap).
    from sqlalchemy import case, func

    # Only a revision measured against the PREVIOUS one: a first capture records 0 against
    # nothing, and a "baseline"/legacy row measures drift from the first capture, which can
    # come back near zero after large changes in between.
    small = (LawRevision.diff_basis == "previous") & (
        func.abs(func.coalesce(LawRevision.delta_bytes, SMALL_REVISION_CHARS + 1)) <= SMALL_REVISION_CHARS
    )
    rev_counts: dict[int, tuple[int, int]] = {
        doc_id: (int(total), int(n_small or 0))
        for doc_id, total, n_small in session.query(
            LawRevision.document_id,
            func.count(LawRevision.id),
            func.sum(case((small, 1), else_=0)),
        ).group_by(LawRevision.document_id)
    }

    per_document: list[dict] = []
    re_extracted = 0
    with_residue = 0
    marker_counts: dict[str, int] = {}
    never_checked = 0
    with_small_revisions = 0
    small_revisions_total = 0

    from src.api.law import _verdict_of  # the ONE classification, reused (never a 2nd guess)

    verdicts: dict[str, int] = {}

    for d in docs:
        status = d.last_status or ""
        verdict = _verdict_of(d.last_status)
        verdicts[verdict] = verdicts.get(verdict, 0) + 1
        was_re_extracted = status.lower().startswith(_RE_EXTRACT_PREFIX)
        if was_re_extracted:
            re_extracted += 1
        if d.last_checked_at is None:
            never_checked += 1
        # One law's text at a time, asked as a column so the rows above never hold it (row 1483).
        stored_text = (
            session.query(LawDocument.latest_text).filter(LawDocument.id == d.id).scalar()
            or session.query(LawDocument.baseline_text).filter(LawDocument.id == d.id).scalar()
        )
        markers = _residue_in(stored_text)
        if markers:
            with_residue += 1
            for m in markers:
                marker_counts[m] = marker_counts.get(m, 0) + 1
        n_revisions, n_small = rev_counts.get(d.id, (0, 0))
        if n_small:
            with_small_revisions += 1
            small_revisions_total += n_small
        if len(per_document) < _MAX_LISTED:
            latest_small_diff = None
            if n_small:
                newest = (
                    session.query(LawRevision.delta_bytes, LawRevision.diff, LawRevision.observed_at,
                                  LawRevision.flag_reasons)
                    .filter(LawRevision.document_id == d.id)
                    .filter(small)
                    .order_by(LawRevision.id.desc())
                    .first()
                )
                if newest is not None:
                    # A counted diff's notes (row 1278) are the app's words, not the change.
                    diff_text = "\n".join(ln for ln in (newest.diff or "").splitlines() if ln not in COUNTED_NOTES)
                    latest_small_diff = {
                        "delta_bytes": newest.delta_bytes,
                        "observed_at": newest.observed_at.isoformat() if newest.observed_at else None,
                        "diff_excerpt": diff_text[:_SMALL_DIFF_EXCERPT_CHARS],
                        "diff_truncated": len(diff_text) > _SMALL_DIFF_EXCERPT_CHARS,
                        # Counted rather than aligned (row 1278): the excerpt lacks the notes.
                        "diff_counted": (newest.diff or "").startswith(COUNTED_DIFF_NOTE),
                        # R1136: "reordered" (counted, notes only), "moved" (aligned) or None,
                        # so an empty excerpt never reads as an empty change.
                        "reorder": law_reorder_kind(newest.flag_reasons, newest.diff),
                    }
            per_document.append(
                {
                    "id": d.id,
                    "jurisdiction": d.jurisdiction,
                    "title": d.title,
                    "chars_stored": len(stored_text) if stored_text else 0,
                    "re_extracted": was_re_extracted,
                    "chrome_residue": markers,
                    # Exact: a law article should carry no publication date, because the
                    # only date we had was the day we polled it.
                    "stored_publication_date": (
                        str(dated[d.id]) if d.id in dated else None
                    ),
                    "last_status": d.last_status,
                    "verdict": verdict,
                    "revisions": n_revisions,
                    "small_revisions": n_small,
                    "latest_small_revision": latest_small_diff,
                    "last_checked_at": (
                        d.last_checked_at.isoformat() if d.last_checked_at is not None else None
                    ),
                }
            )

    return {
        "documents": len(docs),
        "not_watched": not_watched,
        "never_checked": never_checked,
        "re_extracted": re_extracted,
        "last_status_mix": dict(sorted(verdicts.items())),
        "with_chrome_residue": with_residue,
        "chrome_markers_found": dict(sorted(marker_counts.items())),
        "stored_publication_dates": len(dated),
        "with_small_revisions": with_small_revisions,
        "small_revisions": small_revisions_total,
        "small_revision_chars": SMALL_REVISION_CHARS,
        "strip_version": BOILERPLATE_STRIP_VERSION,
        "per_document": per_document,
        "listed": len(per_document),
        "truncated": max(0, len(docs) - len(per_document)),
        "structured": _structured_section(),
        "method": (
            "Read from stored data only -- no fetch. Every figure is over the watched documents; `not_watched` counts the others "
            "(collected from a publisher's list, or no longer tracked), whose texts are not read here. `re_extracted` is the tracker's own "
            "recorded status for a baseline it re-read through the strip stage, on the one "
            "poll that re-read it; `last_status_mix` classifies every document's last "
            "recorded status with the Law tab's own verdicts; `never_checked` counts "
            "documents with no check time; `last_checked_at` is the time of the last "
            "attempt, in UTC; "
            "`stored_publication_dates` counts law corpus articles still carrying a "
            "published_at, which should be zero once each document has synced once, "
            "because the only date available was the day we polled the page. "
            "`chrome_markers_found` counts occurrences of a fixed vocabulary of observed "
            "page chrome in the stored body. "
            "`revisions` counts the recorded revisions of each document; `small_revisions` "
            "those measured against the previous revision whose length moved by at most "
            "`small_revision_chars` characters (a first capture is never one), and "
            "`latest_small_revision` quotes the newest one's stored diff (capped) so a "
            "reader can see what changed without fetching the page; `diff_counted` says the "
            "diff was counted rather than aligned, and its notes are left out of the excerpt, "
            "so an empty excerpt with `diff_counted` means the text was only reordered."
        ),
        "caveat": (
            "Chrome residue is NOT evidence that the strip stage did not run: the strip "
            "removes what the markup declares to be chrome and deliberately leaves the "
            "rest, because a text heuristic would also eat an Act's section headings. "
            "Residue measures that stated limit. The marker list is a FLOOR -- zero means "
            "none of these markers, never no chrome. `re_extracted` is not a count of "
            "documents still to heal: the next unchanged poll records `unchanged`, so a "
            "fully healed install shows few or none. Whether a given document ever healed "
            "is not recorded anywhere. A `verdict` of error, deferred, robots_blocked, robots_unread, "
            "empty, not_fully_read or never_checked says its last check stored no fresh body, so it is a "
            "CANDIDATE for still holding pre-strip text, never proof: a document that healed "
            "long ago and fails today reads the same. A small revision is not a "
            "verdict either: a real amendment can move a text by a byte, and a page whose "
            "chrome carries a counter or a date records a revision on every poll; the "
            "quoted diff is there so a reader can tell which."
        ),
    }


#: Each adapter this build has and the bundled file its self-test reads.
_ADAPTER_FIXTURES: tuple[tuple[str, str], ...] = (("clml", "example_act.clml.xml"), ("gii", "gii/gg_excerpt.xml"))


def _adapter_selftests() -> dict[str, dict]:
    """Run each adapter on its own bundled file. ``ok`` is ``None`` with ``state: "sample-missing"`` where the install carries no
    ``tests/`` folder (a wheel does not): nothing was tested, which is not a parser that failed."""
    from pathlib import Path

    from src.law.adapters import AdapterRefusal
    from src.law.adapters.clml import parse_clml
    from src.law.adapters.gii import parse_gii

    parsers = {"clml": parse_clml, "gii": parse_gii}
    root = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "law"
    out: dict[str, dict] = {}
    for name, rel in _ADAPTER_FIXTURES:
        row: dict = {"fixture": rel, "ok": None, "state": "sample-missing"}
        out[name] = row
        if not (root / rel).is_file():
            continue
        try:
            parsed = parsers[name]((root / rel).read_bytes(), retrieved_on=None)
        except (AdapterRefusal, OSError) as exc:
            # A diagnostic that cannot run its own check says so; it never reports a pass.
            row.update(ok=False, state="failed", error=record_text(exc, typed=True))
            continue
        row.update(
            ok=True, state="passed", provisions=len(parsed.provisions), text_recovered_pct=round(100 * parsed.text_recovered_pct, 1),
            unknown_elements=parsed.unknown_elements,
        )
    return out


def _structured_held() -> dict:
    """What the law history file (law.db) holds from the adapters: documents with at least one stored article or section, and how
    many stored articles and sections. An install with no such file holds none; one that cannot be read says so (``None``)."""
    from sqlalchemy import func, select

    from src.law.lane_models import LawProvision
    from src.versioned.store import lane_exists, lane_session

    if not lane_exists("law"):
        return {"documents_captured": 0, "provisions_stored": 0, "error": None}
    try:
        with lane_session("law") as lane:
            docs, rows = lane.execute(select(func.count(func.distinct(LawProvision.document_lane_key)), func.count())).one()
    except Exception as exc:  # noqa: BLE001 - a diagnostic reports the file it could not read, it does not fail on it
        return {"documents_captured": None, "provisions_stored": None, "error": record_text(exc, typed=True)}
    return {"documents_captured": int(docs), "provisions_stored": int(rows), "error": None}


def _structured_section() -> dict:
    """The structured half: which adapters this build has, whether each still reads its bundled file, and what they captured here."""
    return {
        "adapters": [name for name, _rel in _ADAPTER_FIXTURES],
        **_structured_held(),
        "adapter_selftest": _adapter_selftests(),
        "note": (
            "`documents_captured` counts the law documents whose articles or sections an adapter stored in law.db, and "
            "`provisions_stored` those articles and sections over every stored version; null means law.db could not be read (see `error`). "
            "The XML itself is not kept, so nothing is re-parsed here. Each self-test runs one adapter on a file bundled with the "
            "source tree (see tests/fixtures/law/PROVENANCE.md): it shows the parser runs in this install, not that it "
            "reads the live site; `sample-missing` means the install does not carry that file, so nothing was tested."
        ),
    }
