"""The medical lane's store: what is kept from a parsed NLM file, and how (S07-01 S1; R745, R746).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

R745 IS THIS MODULE'S CONTRACT. A bulk file is the TRANSPORT; a record is KEPT only when its PMID,
DOI or PMCID is in the wanted set (the ids the user's corpus cites, gathered by the caller, plus
the ids the user named in ``medical_wanted``). Everything else in the file is dropped after the
pass, so a large download stores little; the baseline is never ingested whole.

It never touches the network and never reads the corpus: the caller hands it a parsed stream and
the corpus-cited ids. That is what lets every rule here be tested against a fixture with nothing
else running.

WHAT A PASS DOES TO A KEPT RECORD.
* New (PMID, version): inserted, with the file that stated it.
* Seen before: its fields are replaced by the newer file's, because NLM re-issues a record when it
  changes it -- and if the PROVENANCE CLASS changed (journal -> retracted is the case that
  matters), a ``medical_class_changes`` row records it with the file, so the date a paper became
  retracted in this install's copy is never lost to the overwrite.
* Withdrawn (``DeleteCitation``): the row is MARKED, never removed; the corpus may cite it.

A pass that fails leaves its ``medical_files`` row ``failed`` with the error's class, and every
kept change it made is rolled back with it: one file is one transaction, so a half-applied file
never reads as applied.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.medical.lane_models import (
    WANTED_KINDS,
    MedicalCited,
    MedicalClassChange,
    MedicalFile,
    MedicalPaper,
    MedicalRetractionCheck,
    MedicalWanted,
)
from src.medical.pubmed_xml import ParseTally, PubmedDeletion, PubmedRecord

LANE = "medical"

_PMID = re.compile(r"[1-9][0-9]{0,9}")
_PMCID = re.compile(r"PMC[1-9][0-9]{0,9}")
#: NLM's own file names: ``pubmed25n0001.xml.gz`` (baseline) or ``pubmed25n1300.xml.gz`` (update).
FILE_NAME = re.compile(r"pubmed([0-9]{2})n([0-9]{4})\.xml(\.gz)?")


def file_sequence(name: str) -> tuple[int, int]:
    """(release year, file number) of an NLM file: the order NLM published them in.

    A later file states a record as NLM holds it LATER, so an older file applied after a newer
    one (a baseline re-scanned for a newly named id, say) may add records the store lacks but may
    never overwrite or withdraw one a newer file stated. ``(-1, -1)`` for a name that is not
    NLM's (only ``record_failed_file`` stores one), so it never outranks a real file.
    """
    m = FILE_NAME.fullmatch(name or "")
    return (int(m.group(1)), int(m.group(2))) if m else (-1, -1)


def normalise_id(kind: str, value: str) -> str:
    """One spelling per identifier, or ``ValueError`` naming what is wrong.

    A DOI is case-insensitive (DOI handbook §2.4) and is written in many URL forms; a PMCID keeps
    its ``PMC`` prefix; a PMID is digits. The same function serves the user's input and the
    corpus's citations, so the two can only ever be compared in one spelling.
    """
    if kind not in WANTED_KINDS:
        raise ValueError(f"unknown identifier kind {kind!r}; known kinds are {', '.join(WANTED_KINDS)}")
    v = (value or "").strip()
    if kind == "pmid":
        if not _PMID.fullmatch(v):
            raise ValueError("a PMID is a whole number")
        return v
    if kind == "pmcid":
        v = v.upper()
        if not v.startswith("PMC"):
            v = "PMC" + v
        if not _PMCID.fullmatch(v):
            raise ValueError("a PMCID is PMC followed by digits")
        return v
    low = v.lower()
    for prefix in (
        "https://doi.org/",
        "http://doi.org/",
        "https://dx.doi.org/",
        "http://dx.doi.org/",
        "doi.org/",
        "dx.doi.org/",
        "doi:",
    ):
        if low.startswith(prefix):
            low = low[len(prefix) :].lstrip()  # "doi: 10.x/y" is how many references print it
            break
    if not (low.startswith("10.") and "/" in low) or len(low) > 300 or any(c.isspace() for c in low):
        raise ValueError("a DOI starts with 10. and has a / in it")
    return low


@dataclass
class Wanted:
    """The ids a pass keeps, each already through :func:`normalise_id`."""

    pmid: set[str] = field(default_factory=set)
    doi: set[str] = field(default_factory=set)
    pmcid: set[str] = field(default_factory=set)

    def _set(self, kind: str) -> set[str]:
        sets = {"pmid": self.pmid, "doi": self.doi, "pmcid": self.pmcid}
        if kind not in sets:
            raise ValueError(f"unknown identifier kind {kind!r}")
        return sets[kind]

    def add(self, kind: str, value: str) -> None:
        self._set(kind).add(normalise_id(kind, value))

    def matches(self, rec: PubmedRecord) -> bool:
        if str(rec.pmid) in self.pmid:
            return True
        if rec.doi and rec.doi.lower() in self.doi:
            return True
        return bool(rec.pmcid and rec.pmcid in self.pmcid)

    def __len__(self) -> int:
        return len(self.pmid) + len(self.doi) + len(self.pmcid)


def add_wanted(session: Session, kind: str, value: str) -> str:
    """Name an id to keep. Returns its normalised form; naming it twice is not an error."""
    norm = normalise_id(kind, value)
    exists = session.execute(
        select(MedicalWanted.id).where(MedicalWanted.id_kind == kind, MedicalWanted.value == norm)
    ).first()
    if exists is None:
        session.add(MedicalWanted(id_kind=kind, value=norm))
        session.flush()
    return norm


def remove_wanted(session: Session, kind: str, value: str) -> bool:
    """Stop naming an id. The record already kept stays: removing a wish is not deleting a paper."""
    norm = normalise_id(kind, value)
    row = session.execute(
        select(MedicalWanted).where(MedicalWanted.id_kind == kind, MedicalWanted.value == norm)
    ).scalar_one_or_none()
    if row is None:
        return False
    session.delete(row)
    session.flush()
    return True


def user_wanted(session: Session) -> Wanted:
    out = Wanted()
    for kind, value in session.execute(select(MedicalWanted.id_kind, MedicalWanted.value)):
        out._set(kind).add(value)
    return out


def replace_cited(session: Session, cited: Wanted) -> int:
    """Store the corpus-cited ids the last scan found, replacing the previous snapshot whole."""
    from sqlalchemy import delete

    session.execute(delete(MedicalCited))
    now = _now()
    n = 0
    for kind in WANTED_KINDS:
        for value in sorted(cited._set(kind)):
            session.add(MedicalCited(id_kind=kind, value=value, seen_at=now))
            n += 1
    session.flush()
    return n


def cited_wanted(session: Session) -> Wanted:
    out = Wanted()
    for kind, value in session.execute(select(MedicalCited.id_kind, MedicalCited.value)):
        out._set(kind).add(value)
    return out


def coverage(session: Session) -> dict:
    """How many of the ids the corpus cites (and the user named) have a kept record, and how many do not.

    R750: a cited paper with no kept record is NOT FOUND YET, never "does not exist": the update
    files carry only the papers NLM revised recently, so most cited papers are absent from them.
    The count of the ones not found is part of the answer, so the UI can say it beside the rest.
    """
    papers = session.execute(select(MedicalPaper.pmid, MedicalPaper.doi, MedicalPaper.pmcid)).all()
    have = {
        "pmid": {str(p) for p, _d, _c in papers},
        "doi": {d.lower() for _p, d, _c in papers if d},
        "pmcid": {c for _p, _d, c in papers if c},
    }

    def _count(w: Wanted) -> tuple[int, int]:
        total = found = 0
        for kind in WANTED_KINDS:
            ids = w._set(kind)
            total += len(ids)
            found += len(ids & have[kind])
        return total, found

    cited_total, cited_found = _count(cited_wanted(session))
    named_total, named_found = _count(user_wanted(session))
    return {
        "cited": cited_total,
        "cited_found": cited_found,
        "cited_not_found": cited_total - cited_found,
        "named": named_total,
        "named_found": named_found,
        "named_not_found": named_total - named_found,
    }


def _now() -> datetime:
    return datetime.now(UTC)


def _fields(rec: PubmedRecord) -> dict:
    return {
        "citation_status": rec.citation_status,
        "title": rec.title,
        "vernacular_title": rec.vernacular_title,
        "abstract_json": (
            json.dumps([[s.label, s.text] for s in rec.abstract], ensure_ascii=False) if rec.abstract is not None else None
        ),
        "abstract_copyright": rec.abstract_copyright,
        "journal": (rec.journal or None) and rec.journal[:512],
        "pub_date": rec.pub_date,
        "pub_date_text": (rec.pub_date_text or None) and rec.pub_date_text[:128],
        "languages_json": json.dumps(list(rec.languages)),
        "publication_types_json": json.dumps(list(rec.publication_types), ensure_ascii=False),
        "mesh_json": json.dumps(list(rec.mesh), ensure_ascii=False),
        "keywords_json": json.dumps(list(rec.keywords), ensure_ascii=False),
        "doi": rec.doi.lower() if rec.doi else None,
        "pmcid": rec.pmcid,
        "provenance_class": rec.provenance_class,
        "notice_kind": rec.notice_kind,
        "status_links_json": json.dumps([[lk.ref_type, lk.pmid, lk.source] for lk in rec.status_links], ensure_ascii=False),
        "text_truncated": rec.text_truncated,
    }


def _last_word(row: MedicalPaper) -> tuple[int, int]:
    """The newest file that said anything about this record: the one that stated it, or the one
    that withdrew it. An older file may neither overwrite the first nor undo the second."""
    return max(file_sequence(row.source_file), file_sequence(row.withdrawn_in_file or ""))


def apply_file(
    session: Session,
    name: str,
    items: Iterable[PubmedRecord | PubmedDeletion],
    tally: ParseTally,
    wanted: Wanted,
    *,
    size_bytes: int | None = None,
    sha256: str | None = None,
) -> dict:
    """Keep the wanted records of one parsed file, mark the withdrawals of kept ones, record the file.

    ``items`` is the parser's stream (``parse_pubmed``); ``tally`` the same tally object the parser
    is filling, read after the stream is exhausted. The caller owns the transaction: on any
    exception nothing here was committed, and the caller records the file as failed with
    :func:`record_failed_file` in a transaction of its own.
    """
    if not FILE_NAME.fullmatch(name):
        raise ValueError("not an NLM PubMed file name")
    seq = file_sequence(name)
    kept = updated = withdrawn = older_skipped = 0
    for item in items:
        if isinstance(item, PubmedDeletion):
            # The withdrawn VERSION only: a deletion of version 2 leaves version 1 as it was.
            # Every test is made on the loaded row in Python, never in SQL: the lane's sessions
            # do not autoflush, so a withdrawal or restatement earlier in this same file is
            # visible on the object and not yet in the database.
            gone = session.execute(
                select(MedicalPaper).where(
                    MedicalPaper.pmid == item.pmid,
                    MedicalPaper.version == item.version,
                )
            ).scalar_one_or_none()
            if gone is None:
                continue
            if _last_word(gone) > seq:
                older_skipped += 1  # a newer file stated or withdrew it after this one
                continue
            if gone.withdrawn_at is not None:
                continue  # already withdrawn, by this file or an older one: counted once
            gone.withdrawn_at = _now()
            gone.withdrawn_in_file = name
            withdrawn += 1
            continue
        if not wanted.matches(item):
            continue  # R745: the rest of the file is the transport, never the store.
        row = session.execute(
            select(MedicalPaper).where(MedicalPaper.pmid == item.pmid, MedicalPaper.version == item.version)
        ).scalar_one_or_none()
        values = _fields(item)
        if row is None:
            session.add(MedicalPaper(pmid=item.pmid, version=item.version, source_file=name, **values))
            # Flushed at once: the lane's sessions do not autoflush, and the same record stated
            # again later in this file, or withdrawn later in it, must find this row, not insert
            # a second one that breaks the unique key and loses the whole pass.
            session.flush()
            kept += 1
            continue
        if _last_word(row) > seq:
            older_skipped += 1  # an older file never overwrites or restores what a newer one said
            continue
        if row.provenance_class != item.provenance_class:
            session.add(
                MedicalClassChange(
                    pmid=item.pmid,
                    version=item.version,
                    from_class=row.provenance_class,
                    to_class=item.provenance_class,
                    source_file=name,
                )
            )
        for key, value in values.items():
            setattr(row, key, value)
        row.source_file = name
        row.last_seen_at = _now()
        # A record a later file states again is no longer withdrawn: NLM put it back.
        row.withdrawn_at = None
        row.withdrawn_in_file = None
        updated += 1
    session.add(
        MedicalFile(
            name=name,
            size_bytes=size_bytes,
            sha256=sha256,
            finished_at=_now(),
            status="finished",
            articles_read=tally.articles,
            deletions_read=tally.deletions,
            books_skipped=tally.books_skipped,
            skipped_json=json.dumps(tally.skipped, sort_keys=True),
            kept=kept,
            updated=updated,
            withdrawn=withdrawn,
            older_skipped=older_skipped,
        )
    )
    session.flush()
    return {
        "file": name,
        "read": tally.articles,
        "kept": kept,
        "updated": updated,
        "withdrawn": withdrawn,
        "older_skipped": older_skipped,
    }


def record_failed_file(session: Session, name: str, error_class: str) -> None:
    """A pass that did not finish says so; its kept changes were rolled back with it."""
    session.add(
        MedicalFile(
            name=name if FILE_NAME.fullmatch(name) else "unnamed",
            status="failed",
            error=error_class[:128],
            finished_at=_now(),
        )
    )
    session.flush()


def summary(session: Session) -> dict:
    """Counts per provenance class, withdrawn, and the newest finished file. Local only."""
    from sqlalchemy import func

    by_class: dict[str, int] = {
        str(k): int(n)
        for k, n in session.execute(
            select(MedicalPaper.provenance_class, func.count()).group_by(MedicalPaper.provenance_class)
        ).all()
    }
    finished = session.execute(
        select(MedicalFile.name, MedicalFile.finished_at).where(MedicalFile.status == "finished")
    ).all()
    # The NEWEST file by NLM's own sequence, never by when this install happened to apply it.
    last = max(finished, key=lambda r: (file_sequence(r[0]), r[1] or datetime.min.replace(tzinfo=UTC))) if finished else None
    return {
        "papers": sum(by_class.values()),
        "by_class": {k: int(by_class.get(k, 0)) for k in ("journal", "preprint", "retracted")},
        "withdrawn": int(
            session.execute(select(func.count()).select_from(MedicalPaper).where(MedicalPaper.withdrawn_at.is_not(None))).scalar()
            or 0
        ),
        "wanted_named": int(session.execute(select(func.count()).select_from(MedicalWanted)).scalar() or 0),
        "last_file": (
            {"name": last[0], "finished_at": last[1].isoformat() if last[1] else None} if last else None
        ),
    }


#: Status links that name a later notice about THIS record (the paper itself was corrected or flagged).
_IN_CHUNK = 900
_ABOUT_THIS = {"ErratumIn": "erratum", "ExpressionOfConcernIn": "concern", "RetractionIn": "retraction",
               "RetractedandRepublishedIn": "retraction"}


def papers_cited_by(session: Session, cited: dict[int, Wanted]) -> dict:
    """The kept records a set of articles cites, each with the articles that cite it. Local only.

    ``cited`` maps an article id to the paper ids its links name. A paper is listed at its NEWEST
    kept version, with its provenance class as the record states it, the notices the record links
    to (an erratum, an expression of concern, a retraction), the date this install first saw it
    become retracted (when it changed class here), and its withdrawal mark. An id with no kept
    record is counted in ``not_found`` and never listed: R750, a paper missing HERE is not missing
    from PubMed. Nothing is scored or interpreted; the order is by how many of the articles cite
    the paper, then by PMID, so equal counts never read as a ranking between them.
    """
    union = Wanted()
    for w in cited.values():
        for kind in WANTED_KINDS:
            union._set(kind).update(w._set(kind))
    if not len(union):
        return {"papers": [], "cited": 0, "found": 0, "not_found": 0}
    rows: list[MedicalPaper] = []
    seen_rows: set[int] = set()
    for column, values in ((MedicalPaper.pmid, sorted(int(p) for p in union.pmid)), (MedicalPaper.doi, sorted(union.doi)),
                           (MedicalPaper.pmcid, sorted(union.pmcid))):
        for i in range(0, len(values), _IN_CHUNK):  # the repo's bound-variable ceiling, one chunk at a time
            for r in session.execute(select(MedicalPaper).where(column.in_(values[i:i + _IN_CHUNK]))).scalars():
                if r.id not in seen_rows:
                    seen_rows.add(r.id)
                    rows.append(r)
    newest: dict[int, MedicalPaper] = {}
    for r in rows:
        if r.pmid not in newest or r.version > newest[r.pmid].version:
            newest[r.pmid] = r
    found_ids: dict[str, set[str]] = {"pmid": set(), "doi": set(), "pmcid": set()}
    for r in rows:
        found_ids["pmid"].add(str(r.pmid))
        if r.doi:
            found_ids["doi"].add(r.doi)
        if r.pmcid:
            found_ids["pmcid"].add(r.pmcid)
    retracted_at: dict[int, datetime] = {}
    kept = sorted(newest)
    for i in range(0, len(kept), _IN_CHUNK):
        for pmid, at in session.execute(
            select(MedicalClassChange.pmid, MedicalClassChange.recorded_at).where(
                MedicalClassChange.pmid.in_(kept[i:i + _IN_CHUNK]), MedicalClassChange.to_class == "retracted"
            )
        ).all():
            if pmid not in retracted_at or at < retracted_at[pmid]:
                retracted_at[pmid] = at
    checks = retraction_checks(session, sorted({r.doi for r in newest.values() if r.doi}))
    papers: list[dict[str, Any]] = []
    for pmid, r in newest.items():
        citing = sorted(
            aid for aid, w in cited.items()
            if str(pmid) in w.pmid or (r.doi and r.doi in w.doi) or (r.pmcid and r.pmcid in w.pmcid)
        )
        notices = sorted({_ABOUT_THIS[lk[0]] for lk in json.loads(r.status_links_json or "[]")
                          if isinstance(lk, list) and lk and lk[0] in _ABOUT_THIS})
        seen_retracted = retracted_at.get(pmid)
        papers.append({
            "pmid": pmid,
            "version": r.version,
            "title": r.title,
            "vernacular_title": r.vernacular_title,
            "journal": r.journal,
            "pub_date": r.pub_date or r.pub_date_text,
            "doi": r.doi,
            "pmcid": r.pmcid,
            "provenance_class": r.provenance_class,
            "notice_kind": r.notice_kind,
            "notices": notices,
            "retracted_seen_at": seen_retracted.isoformat() if seen_retracted else None,
            "withdrawn": r.withdrawn_at is not None,
            "has_abstract": r.abstract_json is not None,
            "source_file": r.source_file,
            "cited_by": len(citing),
            "article_ids": citing,  # every citing article (row 523): the button opens what "Cited by {n}" counts
            # Row 1002: Crossref's word beside PubMed's, never over it. None = never asked: "not checked", not "not retracted".
            "crossref": checks.get(r.doi) if r.doi else None,
        })
    papers.sort(key=lambda p: (-p["cited_by"], p["pmid"]))
    found = sum(len(union._set(k) & found_ids[k]) for k in WANTED_KINDS)
    return {"papers": papers, "cited": len(union), "found": found, "not_found": len(union) - found}


# --- Row 1002 (R1004): the Crossref retraction join ---------------------------------------------------------


def retraction_todo(session: Session, sendable: Any) -> tuple[list[str], int]:
    """The kept papers' DOIs in the order a check asks them, and how many cannot be sent as a plain path.

    Never asked first, then the ones whose only attempts failed, then the oldest answer first: a click always reaches the
    papers least known. ``sendable`` is ``src.medical.crossref.sendable`` (passed in, so this module stays network-free).
    """
    dois = sorted({d for (d,) in session.execute(select(MedicalPaper.doi).where(MedicalPaper.doi.is_not(None))).all() if d})
    known = {
        d: (at, failed)
        for d, at, failed in session.execute(
            select(MedicalRetractionCheck.doi, MedicalRetractionCheck.checked_at, MedicalRetractionCheck.last_failed_at)
        ).all()
    }
    ok = [d for d in dois if sendable(d)]
    floor = datetime.min.replace(tzinfo=UTC)

    def key(d: str) -> tuple[int, datetime, str]:
        if d not in known:
            return (0, floor, d)
        at, failed = known[d]
        if at is None:
            return (1, failed or floor, d)
        return (2, at, d)

    return sorted(ok, key=key), len(dois) - len(ok)


def record_retraction_check(
    session: Session, doi: str, outcome: str, notices: list[dict], *, error_class: str | None, checked_at: datetime
) -> bool:
    """Store one answer for a DOI. A failure never overwrites an earlier answer: it stamps the attempt and its class. An
    answer that differs from the stored one replaces it and keeps it, dated, among the earlier answers (row 1050).

    Returns True when an earlier answer was KEPT in place of this one (a failure or a "not found" after an answer)."""
    row = session.execute(select(MedicalRetractionCheck).where(MedicalRetractionCheck.doi == doi)).scalar_one_or_none()
    if outcome == "failed":
        if row is None:
            session.add(MedicalRetractionCheck(doi=doi, outcome="failed", checked_at=None, notices_json="[]",
                                               last_failed_at=checked_at, error=(error_class or "")[:64] or None))
        else:
            row.last_failed_at = checked_at
            row.error = (error_class or "")[:64] or None
        session.flush()
        return row is not None and row.outcome != "failed"
    if outcome == "not_in_crossref" and row is not None and row.outcome in ("retracted", "notice", "none_listed"):
        # Crossref knew this DOI before: a later "not found" is more likely a fault than a withdrawn record, and must not
        # wipe a dated answer (a known retraction least of all). Stamped as an attempt that did not answer.
        row.last_failed_at = checked_at
        row.error = "not found after an earlier answer"
        session.flush()
        return True
    payload = json.dumps(notices, ensure_ascii=False, sort_keys=True)
    if row is None:
        session.add(MedicalRetractionCheck(doi=doi, outcome=outcome, checked_at=checked_at, notices_json=payload))
    else:
        if row.checked_at is not None and (row.outcome, _notice_set(row.notices_json)) != (outcome, _notice_set(payload)):
            # Row 1050 (audit D3-7): a DIFFERENT answer. The one it replaces is kept with its date, never overwritten silently.
            row.history_json = _with_earlier_answer(row.history_json, row.outcome, row.checked_at, row.notices_json)
        row.outcome, row.checked_at, row.notices_json = outcome, checked_at, payload
        row.last_failed_at, row.error = None, None
    session.flush()
    return False


def _notice_set(notices_json: str | None) -> frozenset[str]:
    """The notices of an answer as a set of canonical texts: the same notices listed in another order (Crossref's order is not
    fixed) are the same answer, not a change (Opus read of #2695). Unreadable text compares as itself."""
    try:
        items = json.loads(notices_json or "[]")
    except ValueError:
        return frozenset({notices_json or ""})
    if not isinstance(items, list):
        return frozenset({notices_json or ""})
    return frozenset(json.dumps(i, ensure_ascii=False, sort_keys=True) for i in items)


#: Row 1050: the earlier answers kept per DOI, newest. Crossref's record of one paper changes a handful of times at most; the
#: cap only bounds a pathological flip-flop.
RETRACTION_HISTORY_MAX = 50


def _with_earlier_answer(history_json: str | None, outcome: str, checked_at: datetime, notices_json: str | None) -> str:
    try:
        history = json.loads(history_json or "[]")
    except ValueError:
        history = []  # an unreadable list is replaced; the answer being kept now is still kept
    if not isinstance(history, list):
        history = []
    try:
        notices = json.loads(notices_json or "[]")
    except ValueError:
        notices = []
    history.append({"outcome": outcome, "checked_at": checked_at.isoformat(), "notices": notices})
    return json.dumps(history[-RETRACTION_HISTORY_MAX:], ensure_ascii=False, sort_keys=True)


def _earlier_answers(history_json: str | None) -> list[dict]:
    try:
        history = json.loads(history_json or "[]")
    except ValueError:
        return []
    return [h for h in history if isinstance(h, dict)] if isinstance(history, list) else []


def retraction_checks(session: Session, dois: list[str]) -> dict[str, dict]:
    """Each DOI's stored Crossref answer, for display: outcome, the date it was read, the notices. Absent = never asked."""
    out: dict[str, dict] = {}
    for i in range(0, len(dois), _IN_CHUNK):
        for row in session.execute(
            select(MedicalRetractionCheck).where(MedicalRetractionCheck.doi.in_(dois[i:i + _IN_CHUNK]))
        ).scalars():
            out[row.doi] = {
                "outcome": row.outcome,
                "checked_at": row.checked_at.isoformat() if row.checked_at else None,
                "notices": json.loads(row.notices_json or "[]"),
                "last_failed_at": row.last_failed_at.isoformat() if row.last_failed_at else None,
                # Row 1050: what Crossref said before, when it said something else (oldest first; empty = no change seen).
                "earlier": _earlier_answers(row.history_json),
            }
    return out


def retraction_summary(session: Session) -> dict:
    """How many kept papers have a DOI, how many were asked and with what answer, how many never: counts only. Local."""
    from sqlalchemy import func

    with_doi = {d for (d,) in session.execute(select(MedicalPaper.doi).where(MedicalPaper.doi.is_not(None))).all() if d}
    by_outcome: dict[str, int] = {}
    newest: datetime | None = None
    asked = 0
    for doi, outcome, at in session.execute(
        select(MedicalRetractionCheck.doi, MedicalRetractionCheck.outcome, MedicalRetractionCheck.checked_at)
    ).all():
        if doi not in with_doi:
            continue  # a check whose paper is no longer kept counts for nothing
        asked += 1
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
        if at is not None and (newest is None or at > newest):
            newest = at
    no_doi = int(
        session.execute(select(func.count()).select_from(MedicalPaper).where(MedicalPaper.doi.is_(None))).scalar() or 0
    )
    # "Checked" is an answer that could list a retraction: a DOI Crossref does not know was not checked THERE (the paper row
    # says so), so it counts with the not checked, and the panel names how many of those it is.
    checked = sum(by_outcome.get(k, 0) for k in ("retracted", "notice", "none_listed"))
    return {
        "with_doi": len(with_doi),
        "no_doi_records": no_doi,
        "checked": checked,
        "not_checked": len(with_doi) - checked,
        "by_outcome": by_outcome,
        "newest_check": newest.isoformat() if newest else None,
    }
