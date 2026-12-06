"""
REMEMBER what this instance qualified -- the export half of the accumulation loop.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE ASK (maintainer, 2026-09-04): "a tool to allow us to remember qualified sources so that
the initial list of sources ... is updated to include only qualified sources, and the rest
... added to the list of sources that aren't yet qualified ... so that any newly fresh
install comprises a list of app-qualified sources to begin with."

This reads a live corpus and emits the overlay ``src.catalog.qualification_overlay`` consumes
(``configs/source_qualification.yml``), plus the SPLIT the ask asks to see: of the sources
that shipped with the app, how many are qualified, how many disqualified, how many still
awaiting a verdict. The round trip is real -- the same schema out as in -- so what an
instance exports is exactly what the next fresh install adopts.

FOUR THINGS IT REFUSES TO BLUR, each of which a single number would hide:

  * SCOPE. Only APP-PROVIDED sources are exported (``catalog.provenance_scope``, reused
    rather than re-derived -- its docstring documents the via:wikidata /
    via:wikidata-discovery trap that makes the naive version silently wrong). A verdict for
    a domain no shipped catalog contains would adopt onto nothing on a fresh install, so
    shipping it is dead weight; the count excluded for that reason is REPORTED, never
    silently dropped.

  * BASIS. Each verdict says whether this instance MEASURED it or INHERITED it (from a
    backup or an earlier overlay). Without that, two instances "agreeing" about a domain
    one of them merely copied from the other reads as independent corroboration -- the
    anti-false-triangulation rule the project already applies to article sources, applied
    to its own verdicts.

  * AGE. ``qualified_at`` travels as reached, never as exported. Re-stamping it would
    restart the re-verification clock on every accumulation run, so a verdict would never
    grow old enough to be re-checked -- an expiry that can never fire.

  * WHAT IS NOT YET JUDGED. The pending count is a first-class figure beside the verdicts,
    because "3,600 sources, 900 qualified" and "3,600 sources, 900 qualified and 2,700 still
    unexamined" are different states of the world and the verdict list alone shows only one.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func

from src.catalog.provenance_scope import app_provided_filter
from src.catalog.qualification import (
    CRITERIA_VERSION,
    CURATED_CRITERIA_VERSION,
    JUDGING_VERDICTS,
    QUALIFIED_RECHECK_MONTHS,
    STATUS_DISQUALIFIED,
    STATUS_QUALIFIED,
    STATUS_UNQUALIFIED,
    VERDICT_CURATED,
    VERDICT_INHERITED,
    qualified_recheck_due_at,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

# A bounded sample of the not-yet-judged domains, so the report SHOWS the pending list
# rather than only counting it -- without embedding tens of thousands of rows in a
# diagnostic that has to stay readable.
PENDING_SAMPLE = 50

BASIS_MEASURED = "measured"
BASIS_INHERITED = "inherited"
# A stamp the curated catalogue carries BY RULING (2026-09-10). Counted, never exported as a
# verdict: every install stamps its own catalogue, and a curation stamp that travelled
# through the overlay would come back reading `inherited` -- an earned verdict it never was.
BASIS_CURATED = "curated"


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _judged_ids(session: Session, *, local_only: bool) -> set[int]:
    from src.catalog.qualification_integrity import not_imported
    from src.database.models import SourceQualificationAttempt as A

    q = session.query(A.source_id).filter(A.verdict.in_(JUDGING_VERDICTS))
    if local_only:
        q = q.filter(not_imported(A))
    return {int(sid) for (sid,) in q.distinct()}


def _locally_measured_ids(session: Session) -> set[int]:
    """Sources this instance actually JUDGED at some point -- an attempt row whose verdict
    is a real judgement that THIS install made. ``inherited`` and ``no_evidence`` rows are excluded
    because neither is this instance measuring anything, and so is an attempt a backup merge brought
    in (``merged_rows`` names it): a source whose whole history was imported is not this install's
    measurement however judged it reads (rule 12 = b; it exports as ``inherited``)."""
    return _judged_ids(session, local_only=True)


def _curated_stamp_ids(session: Session) -> set[int]:
    """Sources whose stamp came from the curated catalogue by ruling (2026-09-10) -- an
    attempt row reading ``curated``. A row whose LIVE stamp is still the catalogue's reads
    curated whatever its history holds (tested first by the caller); otherwise a real
    judgement outranks this, so it only labels rows nothing has measured yet."""
    from src.database.models import SourceQualificationAttempt as A

    return {
        int(sid)
        for (sid,) in session.query(A.source_id)
        .filter(A.verdict == VERDICT_CURATED)
        .distinct()
    }


#: What a criteria version read back from an attempt row may look like to be exported as it is: the shape of every version this code
#: writes. An attempt can come from a merged backup, so the column is not trusted to hold one; anything else exports as ``other``.
_VERSION_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._-]{0,39}")
VERSION_OTHER = "other"


def _disqualifying_attempts(session: Session) -> dict[int, tuple[str, list[str] | None]]:
    """``{source id: (criteria version, failing criteria names)}`` from the NEWEST attempt row that says why each currently
    disqualified source is disqualified (row 790 c): a ``disqualified`` attempt (a judgement, or a hold: each writes its own
    version) or an ``inherited`` one (the version the adopted verdict came with). A source with no such row is absent.

    The names are the ones row 450 stores, kept only when the criteria registry knows them; None when the attempt recorded none (a
    row from before the column, a hold, an inherited verdict), ``[]`` when it judged and stored that nothing failed. Names and a
    version string only: no value, no article text."""
    from src.analytics.source_audit import CRITERIA
    from src.database.models import Source
    from src.database.models import SourceQualificationAttempt as A

    known = {c["name"] for c in CRITERIA}
    out: dict[int, tuple[str, list[str] | None]] = {}
    rows = (
        session.query(A.source_id, A.verdict, A.criteria_version, A.failing_criteria)
        .join(Source, Source.id == A.source_id)
        .filter(Source.status == STATUS_DISQUALIFIED, A.verdict.in_((STATUS_DISQUALIFIED, VERDICT_INHERITED)))
        .order_by(A.attempted_at.asc(), A.id.asc())  # the newest is written last, so it is the one kept
    )
    for sid, verdict, version, failing in rows:
        v = str(version or "")
        names = None
        if verdict == STATUS_DISQUALIFIED and isinstance(failing, str):
            names = sorted({n for n in failing.split(",") if n in known})
        out[int(sid)] = (v if _VERSION_SHAPE.fullmatch(v) else VERSION_OTHER, names)
    return out


def build_overlay_export(session: Session, *, now: datetime | None = None) -> dict:
    """The exportable record of what this instance knows about its shipped sources."""
    from src.database.models import Source

    now = now or datetime.now(UTC)
    measured = _locally_measured_ids(session)
    judged_any = _judged_ids(session, local_only=False)

    app_only = app_provided_filter(Source.tags)
    judged = (
        session.query(Source)
        .filter(app_only, Source.status.in_((STATUS_QUALIFIED, STATUS_DISQUALIFIED)))
        .order_by(Source.domain.asc())
        .all()
    )

    curated_ids = _curated_stamp_ids(session)
    disqualifying = _disqualifying_attempts(session)
    disqualified_by_version: dict[str, int] = {}
    # Rows the boot repair withdrew because an IMPORTED history disagreed with the catalogue's
    # stamp: the verdict they now carry came from another instance's attempt, so they are
    # `inherited` until this install judges them itself, never its own measurement. An unreadable
    # record is said so, not read as "none repaired".
    repaired: dict[str, str | None] = {}
    repair_record_unreadable = False
    repair_runs_unreadable: list[str] = []
    try:
        from src.catalog.qualification_integrity import repair_still_followed, repaired_rows

        repaired, repair_runs_unreadable = repaired_rows()
        repair_record_unreadable = bool(repair_runs_unreadable)
    except Exception:  # noqa: BLE001 - the export still runs; the flag below says what was not checked
        repair_record_unreadable = True
    verdicts = []
    stamp_dates: list[datetime] = []
    past_recheck = 0
    basis_counts = {BASIS_MEASURED: 0, BASIS_INHERITED: 0, BASIS_CURATED: 0}
    status_counts = {STATUS_QUALIFIED: 0, STATUS_DISQUALIFIED: 0}
    curated_stamp_with_judging_history = 0
    repaired_exported_as_inherited = 0
    for s in judged:
        if s.qualification_criteria_version == CURATED_CRITERIA_VERSION:
            # THE LIVE STAMP DECIDES (2026-09-30, diagnostics rank 14). A row still stamped by
            # the curated catalogue is a catalogue default whatever its history holds: judging
            # attempts copied in from another instance's backup made ~2,000 curated rows read
            # "measured" on two field instances, which then shipped as this instance's own
            # verdict and counted as corroboration. Counted apart so the mismatch is visible.
            basis = BASIS_CURATED
            if s.id in judged_any:
                curated_stamp_with_judging_history += 1
        elif s.domain in repaired and repair_still_followed(session, s, repaired[s.domain]):
            # withdrawn by the boot repair on an imported history's say, and no judging attempt this
            # install made is newer than the imported one the repair followed: inherited, whatever
            # its history holds, and shipped as such. A later attempt this install made makes the row
            # `measured` below; one a backup merge brought in (``merged_rows``) never does.
            basis = BASIS_INHERITED
            repaired_exported_as_inherited += 1
        elif s.id in measured:
            basis = BASIS_MEASURED
        elif s.id in curated_ids and s.id not in judged_any:
            # (a catalogue row that took a verdict from a merge has a curated attempt too, and an
            # imported judging attempt beside it: that verdict is `inherited`, below, not the stamp)
            basis = BASIS_CURATED
        else:
            basis = BASIS_INHERITED
        basis_counts[basis] += 1
        status_counts[s.status] += 1
        if basis == BASIS_CURATED:
            # Counted above, never shipped: see BASIS_CURATED.
            continue
        if s.qualified_at is not None:
            stamped = s.qualified_at
            if stamped.tzinfo is None:
                stamped = stamped.replace(tzinfo=UTC)
            stamp_dates.append(stamped)
            if qualified_recheck_due_at(stamped) <= now:
                past_recheck += 1
        row: dict[str, Any] = {
            "domain": s.domain,
            "status": s.status,
            # As REACHED, never as exported -- see the module docstring.
            "qualified_at": _iso(s.qualified_at),
            "criteria_version": s.qualification_criteria_version or CRITERIA_VERSION,
            "basis": basis,
        }
        if s.status == STATUS_DISQUALIFIED:
            # THE VERSION IT WAS JUDGED UNDER, NOT THIS EXPORTER'S (row 790 c). A disqualified row carries no stamp by design
            # (evaluate_and_stamp and the holds clear it), and the line above then filled the gap with today's constant: every
            # disqualified row of an export read as judged under the current criteria, a hold and a pathology verdict alike. The
            # attempt row has the version, and since row 450 the names of the criteria that failed. With no such attempt the
            # version is null, not a guess; ``load_overlay`` then falls back to the file's own version, as it did before.
            version, names = disqualifying.get(s.id, (None, None))
            row["criteria_version"] = version
            row["failing_criteria"] = names
            key = version or "not recorded"
            disqualified_by_version[key] = disqualified_by_version.get(key, 0) + 1
        verdicts.append(row)

    pending_q = (
        session.query(Source)
        .filter(app_only, Source.status == STATUS_UNQUALIFIED)
        .order_by(Source.domain.asc())
    )
    pending_total = pending_q.count()

    # Judged sources this instance found for ITSELF. Counted rather than exported: a fresh
    # install has no such row for the verdict to land on. Reported so the difference between
    # "we judged 900" and "we are shipping 900" is visible.
    out_of_scope = (
        session.query(func.count(Source.id))
        .filter(~app_only, Source.status.in_((STATUS_QUALIFIED, STATUS_DISQUALIFIED)))
        .scalar()
    ) or 0

    app_total = session.query(func.count(Source.id)).filter(app_only).scalar() or 0

    return {
        "generated_at": now.isoformat(),
        "criteria_version": CRITERIA_VERSION,
        "scope": {
            "app_provided_sources": int(app_total),
            "note": (
                "Only sources that SHIPPED with the app are exported: a verdict for a domain "
                "no shipped catalog contains would adopt onto nothing on a fresh install."
            ),
            "judged_but_not_app_provided": int(out_of_scope),
        },
        # THE SPLIT the ask asks to see. `pending` is the second of the two lists -- the
        # sources that are not yet qualified and should be -- and it is a real figure here
        # rather than an absence the reader has to infer from the verdict list's length.
        "split": {
            "qualified": status_counts[STATUS_QUALIFIED],
            # Of the qualified, how many carry the catalogue's stamp rather than a
            # measurement (2026-09-10 ruling). "3,400 qualified" and "3,400 qualified, 2,400
            # of them by curation and not yet re-verified" are different states of the world.
            "qualified_by_curation": basis_counts[BASIS_CURATED],
            "disqualified": status_counts[STATUS_DISQUALIFIED],
            "pending": int(pending_total),
            "total": int(app_total),
        },
        # AGE OF THE VERDICTS. A fresh install defers its first local re-verification by a
        # full QUALIFIED_RECHECK_MONTHS from the day it ADOPTS a shipped stamp, which is what
        # keeps a first download quiet -- so the freshness of the shipped catalog is no longer
        # something each install re-establishes for itself. It is re-established when the
        # maintainer re-cuts the overlay, and this block is how they see that it is time:
        # `past_recheck_interval` is the number of exported verdicts already older than the
        # interval. Dates are the ones the verdicts were REACHED on, never today's.
        "verdict_age": {
            "oldest": _iso(min(stamp_dates)) if stamp_dates else None,
            "newest": _iso(max(stamp_dates)) if stamp_dates else None,
            "past_recheck_interval": past_recheck,
            "dated": len(stamp_dates),
            "recheck_months": QUALIFIED_RECHECK_MONTHS,
            "note": (
                "Counted over verdicts carrying a date (a disqualified row carries none by "
                "design). A high past_recheck_interval means the shipped catalog is due to be "
                "re-cut from fresh instance exports -- installs adopting it will not "
                "re-verify it for themselves until their own interval elapses."
            ),
        },
        "basis": {
            **basis_counts,
            # Rows whose LIVE stamp is the curated catalogue's although they carry judging
            # attempts (copied from a backup, or from before the stamp): read as `curated`.
            "curated_stamp_with_judging_history": curated_stamp_with_judging_history,
            # Rows the boot repair withdrew on an imported history's say and which no judging attempt this
            # install made has overtaken: `inherited`. A newer attempt of its own makes the row
            # `measured`; an imported one (``merged_rows``) does not. If the repair record could not be
            # read this is 0 and says why.
            "repaired_exported_as_inherited": repaired_exported_as_inherited,
            "repair_record_unreadable": repair_record_unreadable,
            # Runs whose record could not be read: the rows they withdrew cannot be named, so such a
            # row may read `measured` here although the verdict came from an imported history.
            "repair_runs_unreadable": repair_runs_unreadable,
            "note": (
                "'measured' means this instance judged the source itself; 'inherited' means "
                "it adopted the verdict from a backup or an earlier overlay; 'curated' means "
                "the row is stamped qualified because it ships in the curated catalogue "
                "(ruling 2026-09-10) and nothing has measured it yet -- counted here, never "
                "exported as a verdict; a row whose live stamp is the catalogue's reads "
                "'curated' even when judging attempts were copied in beside it. Two instances agreeing about an inherited verdict "
                "is one measurement seen twice, not two."
            ),
        },
        # WHAT DISQUALIFIED THE EXPORTED DISQUALIFIED ROWS, by the version of the rule that did (a criteria version, a hold's own
        # version, the version an inherited verdict came with, ``other`` for a stored value that is not shaped like one, or
        # ``not recorded``). Counted over the rows in ``verdicts``, so a curated row is not in it.
        "disqualified_by_criteria_version": dict(sorted(disqualified_by_version.items())),
        "disqualified_by_criteria_version_note": (
            "A disqualified row's criteria_version is the one its newest disqualified or inherited attempt was recorded "
            "under, and failing_criteria the names that attempt stored (null: none recorded, as for a hold, an inherited "
            "verdict or an attempt older than the column; an empty list: judged, nothing stored as failing). The top-level "
            "criteria_version is this exporter's current one and says nothing about a disqualified row."
        ),
        "pending_sample": [s.domain for s in pending_q.limit(PENDING_SAMPLE).all()],
        "pending_sample_note": (
            f"first {PENDING_SAMPLE} by domain of {pending_total}"
            if pending_total > PENDING_SAMPLE
            else "complete"
        ),
        "verdicts": verdicts,
    }


def to_overlay_yaml(export: dict) -> str:
    """Render an export as the overlay file the seeder reads.

    Each row's ``basis`` is carried through: it is not consumed by ``load_overlay`` (which ignores
    unknown keys), but it is what a human merging several instances' exports needs in order
    to tell corroboration from an echo. The export's ``basis`` BLOCK is written as a top-level key only
    when the boot repair's record could not be read (the Merge reads it back to say so).
    """
    import yaml

    doc = {
        "generated_at": export["generated_at"],
        "criteria_version": export["criteria_version"],
        "verdicts": export["verdicts"],
    }
    header = (
        "# Source qualification verdicts, EARNED BY MEASUREMENT on real instances.\n"
        "# Generated by GET /api/diagnostics/source-qualification-export -- do not hand-edit;\n"
        "# merge additional instances' exports in Settings > Advanced > Quality gates >\n"
        "# Build a merged file (or with scripts/merge_source_qualification.py).\n"
        "# A domain absent from this file ships unqualified and is judged by the install's\n"
        "# own first qualification pass, exactly as before this file existed.\n"
    )
    basis = export.get("basis") or {}
    if basis.get("repair_record_unreadable"):
        # Also a KEY, not only the comment below: the Merge reads the file back through a YAML parser,
        # which drops comments, and ``load_overlay`` ignores keys it does not know.
        doc["basis"] = {
            "repair_record_unreadable": True,
            "repair_runs_unreadable": list(basis.get("repair_runs_unreadable") or []),
        }
        runs = ", ".join(basis.get("repair_runs_unreadable") or []) or "the repair index"
        header += (
            "# WARNING: the record of the boot repair could not be read in full (" + runs + ").\n"
            "# A source it withdrew may be labelled `measured` below although its verdict came from an\n"
            "# imported history; do not count this file's verdicts as corroboration until it is read.\n"
        )
    return header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
