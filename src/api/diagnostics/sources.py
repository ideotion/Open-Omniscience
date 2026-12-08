"""
Source quality, audit and qualification-integrity reports.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Part of the mechanical ``src/api/diagnostics.py`` -> package split (Q1139 = a,
2026-09-16): this file is lines 2144-2304 of the pre-split module, verbatim. The
routes, their paths, their methods and their order are unchanged; ``__init__``
imports the submodules in the original file order so the decorators still
register on one router in that order.
"""

from __future__ import annotations

import contextlib
import os
from datetime import datetime

from fastapi import Depends, Query
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.orm import Session

from src.api.country_wire import CountryWireResponse as JSONResponse
from src.api.export_slots import SOURCE_QUALITY, ExportSlot, StallGuarded, export_slot, ran_to_end
from src.database.session import get_db

from ._base import router


# --------------------------------------------------------------------------- #
# Source & article quality triage bundle, saved by the Field data button (R654, R664):
# FIELD_DATA_EXPORTS in src/static/app-diagnostics.js lists this route, so delete it
# only together with that entry.
# --------------------------------------------------------------------------- #
@router.get("/source-quality")
def source_quality(
    download: bool = Query(True),
    seed: int = Query(20260713),
    # Row 798: one at a time, claimed BEFORE the session (a refused request never takes a connection).
    slot: ExportSlot | None = Depends(export_slot(SOURCE_QUALITY)),
    db: Session = Depends(get_db),
) -> Response:
    """Field data export: ONE ZIP with everything an analyst needs to decide, per source,
    whether to EXCLUDE it (bad source) / OPTIMIZE the extractor (a mangled real article) / KEEP it
    (a genuine edge). Detects non-articles THREE independent ways (per-article keyword-stat
    outliers · a text sample from three selectors · per-source keyword fingerprints).

    READ-ONLY, EXPORT-ONLY (no writes to any table), no network, NO composite score — every flag is
    a deduced candidate with its raw value + cohort baseline + n. Plain ``def`` → runs in the
    threadpool (off the event loop); COUNT-ONLY over the whole corpus (the codec decrypts each
    article page once, the documented diagnostic cost); Article.content is decrypted ONLY for the
    bounded text heads of the SAMPLED subset. Private newsletter/mailbox bodies are gated behind
    ``OO_QUALITY_INCLUDE_NEWSLETTER_TEXT`` (default off → counts+metadata only). ``seed`` fixes the
    random-per-source control for reproducibility."""
    import threading
    import time

    from src.analytics.source_quality import (
        ZIP_STOPPED_COMMENT,
        ExportAbandoned,
        iter_quality_report_zip,
    )
    from src.database.maintenance import raise_if_memory_short
    from src.paths import instance_tag

    include_nl = os.getenv("OO_QUALITY_INCLUDE_NEWSLETTER_TEXT", "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    # MEMORY AND THE DRIVE (row 786). This export was running when machines of 1 to 2.5 GB were killed
    # for memory (process memory up about 1 GB in 14 minutes; the attribution to this job is inferred,
    # memory is not measured per thread). It held the whole corpus several times over as Python objects,
    # then every member as bytes, then the zip, then a copy of the zip. Now the zip is STREAMED as it is
    # made: rows are read a page at a time, each record goes to the compressor and out, and nothing the
    # export reads is written to a drive, here or in a temporary folder, on any store (the text heads and
    # keyword data of an encrypted corpus never exist as a file of this app's making). The app's memory
    # stop is consulted between the parts of the work and inside its loops: at the memory guard's floor
    # the export stops and FINISHES the zip, whose manifest (the last member) then carries a ``stopped``
    # block naming the members complete, cut short and absent. An ERROR part-way is ended the same way
    # (reason ``error``, the error's class; its words and traceback go to this machine's log): the status
    # line and headers have gone out by then, and behind this app's middleware an exception raised after
    # that reaches the browser as a clean 200 whose body simply ends, a zip with no directory saved as if
    # whole. A stopped zip carries the archive comment ``oo-stopped``, which the Field data button reads
    # from the file's tail to say the file is partial; a zip with no end record at all it refuses to save.
    # Row 798: the maker keeps the export's slot until it has stopped, a piece still being read in the threadpool when
    # the exchange ends included, so a new export never starts beside one that is still reading. Released with the
    # session, by whichever path ends the maker (its ``finally``, or the response's for a maker that never started),
    # and here if the answer is never made. A direct call (the tests) has no slot.
    let_go = slot.hold() if isinstance(slot, ExportSlot) else (lambda: None)

    def release() -> None:
        try:
            db.close()
        finally:
            let_go()

    try:
        inst = instance_tag()   # which data folder this came from (a random tag kept in it): the Field data button names its files with it
        started = time.monotonic()
        gone = threading.Event()

        def check() -> None:
            if gone.is_set():
                raise ExportAbandoned
            raise_if_memory_short(started=started)

        def zip_pieces():
            # Runs in the threadpool, a piece per call. The session is the request's; it is closed here, when the
            # stream ends, is abandoned, or fails, whichever comes first (closing it twice is harmless). What can
            # still raise out of here is a failure while FINISHING a stopped zip: the body then ends without an
            # end record (the middleware ends it normally and re-raises afterwards, so the server logs it).
            last = b""
            try:
                pieces = iter_quality_report_zip(
                    db,
                    generated_at=datetime.now().isoformat(timespec="seconds"),
                    seed=seed,
                    include_newsletter_text=include_nl,
                    check=check,
                )
                try:
                    for piece in pieces:
                        last = piece[-64:] if len(piece) >= 64 else (last + piece)[-64:]
                        yield piece
                finally:
                    # a close of this generator closes the maker at once, as ``yield from`` did
                    shut = getattr(pieces, "close", None)
                    if shut is not None:
                        shut()
                # Row 798: only a whole zip is a measurement for the next refusal's Retry-After (a stopped one ends
                # with the archive comment; a reader gone or stalled never reaches here).
                if not last.endswith(ZIP_STOPPED_COMMENT):
                    ran_to_end(slot)
            except ExportAbandoned:
                return
            finally:
                release()

        fname = f"oo-source-quality-{datetime.now().strftime('%Y%m%d-%H%M')}-{inst}.zip"
        headers = {"Content-Disposition": f'attachment; filename="{fname}"', "X-OO-Instance": inst}
        return _WatchedStream(zip_pieces(), gone, release, media_type="application/zip", headers=headers)
    except BaseException:
        release()
        raise


class _WatchedStream(StallGuarded, StreamingResponse):
    """A streamed answer whose maker is told when the reader has gone (row 786), or has stopped reading (row 798:
    :class:`~src.api.export_slots.StallGuarded` ends the response when one send waits too long).

    A piece of the source-quality zip can take minutes of corpus reads to make (the first one comes
    after two whole passes), and a call running in the threadpool cannot be interrupted from outside:
    without this, a closed tab would leave the export reading to the end of its pass. ``gone`` is set
    the moment the server reports the disconnect, and when the exchange ends for any reason; the
    export's check reads it once per page of rows and stops there. A generator waiting between two
    pieces is closed here, and ``release`` (the session's close) is called for one that never started."""

    def __init__(self, content, gone, release, **kwargs) -> None:  # noqa: ANN001
        super().__init__(content, **kwargs)
        self._maker = content
        self._gone = gone
        self._release = release

    async def listen_for_disconnect(self, receive) -> None:  # noqa: ANN001
        try:
            await super().listen_for_disconnect(receive)
        finally:
            self._gone.set()

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._gone.set()
            # ValueError: it is still running a piece in the threadpool; its check stops it and it releases itself.
            # Otherwise it is closed here, and released here too: one that never started has run no ``finally``.
            with contextlib.suppress(ValueError):
                self._maker.close()
                self._release()


@router.get("/source-audit")
def source_audit(
    download: bool = Query(False),
    with_furniture: bool = Query(True),
    recency_window: bool = Query(True),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Part-1 Phase-1 STANDING source auditor (FLAG-ONLY this session, ruling Q2a). Per-source
    extraction-VALIDITY status (healthy/watch/degraded/failing) = the categorical rollup of a LIST of
    cohort-relative criteria, each carrying its value + the same-language cohort baseline + n — NEVER
    a blended score. Audits whether a source's scrapes are usable ARTICLES (vs nav/stub/paywall/
    wrong-DOM pages), NEVER editorial merit: terse or atypical prose is legitimate variety and can
    never reach degraded/failing for it (only the furniture-repetition extraction-failure signature,
    corroborated, can).

    READ-ONLY, COUNT-ONLY — reuses the source_quality collectors, so Article.content is never
    decrypted (``with_furniture`` adds a bounded, seeded per-source keyword query). Plain ``def`` →
    threadpool (off the event loop). The ``auto_demote_candidate`` field is computed with the
    auto-demote machinery DEFAULT-OFF (so it is always False here) — this session FLAGS only; enabling
    auto-demote is a later maintainer action gated on the Phase-0 calibration, and even then fires
    only on the extraction-failure signature, never on structural style, never on an allowlisted
    source. A per-region flag-distribution self-audit rides along (the de-US-centring guardrail).
    ``OO_SOURCE_AUDIT_ALLOWLIST`` (comma-separated domains) caps a trusted atypical source at 'watch'.
    ``download=1`` returns a dated attachment.

    ``recency_window`` (RC06, 2026-09-15; default on) adds a SECOND verdict per source over
    the last 90 days BESIDE the whole-history one above -- never replacing it, each with its
    own n and its own cohort. The 90 days are a LABELLED ASSUMPTION: RC06 came back blank and
    takes its register default, while the answer sheet's Q1108 proposes six months over the
    whole history; both answers stand and the payload says so."""
    from src.analytics.source_audit import audit_sources, paired_verdicts

    allow = {d.strip() for d in os.getenv("OO_SOURCE_AUDIT_ALLOWLIST", "").split(",") if d.strip()}
    report = audit_sources(db, allowlist=allow, with_furniture=with_furniture)
    # K8's record (R706): the status counts and per-region failing shares, written where the audit is made. Only the full audit
    # (furniture check included) is recorded: without it a failing source can read as healthy, and the board would keep that.
    if with_furniture:
        from src.monitoring.kpi import record_source_audit_status

        record_source_audit_status(report, allowlisted=len(allow))
    if recency_window:
        # RC06 = a (2026-09-15): BESIDE, never replacing. It is its own key, carrying its own
        # window, its own n per source and its own caveat -- merging it into the rows above
        # would make one verdict look like a correction of the other, and neither corrects
        # anything: a source broken for years and fixed last month, and one that worked for
        # years and broke last month, need both numbers to be told apart.
        #
        # Opt-OUT rather than opt-in, and it costs a second whole-corpus pass: the report is
        # an on-demand diagnostic, and a recency verdict nobody asked for by name is a
        # recency verdict nobody reads. `recency_window=0` turns it off for a caller that
        # only wants the historical rollup.
        report["recency_window"] = paired_verdicts(db)
    headers = {}
    if download:
        fname = f"oo-source-audit-{datetime.now().strftime('%Y%m%d-%H%M')}.json"
        headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    return JSONResponse(report, headers=headers)


@router.get("/qualification-integrity")
def qualification_integrity(db: Session = Depends(get_db)) -> JSONResponse:
    """0.4 Row A's closing clause, as a number: is a previously-DISQUALIFIED source still
    disqualified?

    Row A closes on a committed import at scale, and its clause exists because "a pass that
    only counts ``qualified`` rows cannot see the inversion this row exists to catch" -- the
    2026-07-24 defect, where the merge's column allowlist dropped the qualification stamp and
    a known-bad source arrived carrying ``server_default='unqualified'``, indistinguishable
    from never-judged. Row E asks for tooling because on tens of thousands of sources a
    by-hand spot-check "is exactly the shape of check that gets reported as done without
    being done".

    The attempt log is the "before": ``evaluate_and_stamp`` writes the attempt row and
    ``Source.status`` in one transaction, so for any judged source the two must agree. That
    makes this answerable AFTER an import rather than only around one. Both directions are
    counted apart (laundered / demoted), the examined disqualified sources are NAMED, and a
    corpus with no judgements reports ``not-measurable-here`` rather than a clean bill of
    health. Read-only; counts and names, never a score."""
    from src.catalog.qualification_integrity import qualification_integrity_report

    return JSONResponse(qualification_integrity_report(db))


@router.get("/source-qualification-export")
def source_qualification_export(
    download: bool = Query(False),
    fmt: str = Query("json", pattern="^(json|yaml)$"),
    db: Session = Depends(get_db),
) -> Response:
    """REMEMBER what this instance qualified, so a fresh install does not re-earn it.

    Emits the overlay ``configs/source_qualification.yml`` -- the file the seeder adopts at
    boot -- plus the split the 2026-09-04 ask asks to see: of the sources that shipped with
    the app, how many are qualified, how many disqualified, and how many are still awaiting a
    verdict. Same schema out as in, so what one instance exports is exactly what the next
    fresh install adopts.

    READ-ONLY: it reports verdicts already reached and never judges, fetches or stamps
    anything. Plain ``def`` -> threadpool, off the event loop.

    ``fmt=yaml`` returns the overlay file itself, ready to commit; ``json`` (the default, and
    what the all-diagnostics bundle carries) adds the scope, basis and pending figures that
    explain what the file does and does not contain.
    """
    from src.catalog.qualification_export import build_overlay_export, to_overlay_yaml

    report = build_overlay_export(db)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    if fmt == "yaml":
        headers = {"Content-Disposition": f'attachment; filename="source_qualification-{stamp}.yml"'}
        return Response(to_overlay_yaml(report), media_type="text/yaml", headers=headers)
    from src.paths import instance_tag

    # which data folder this came from (a random tag kept in it), in the header only: the body stays the overlay's schema
    headers = {"X-OO-Instance": instance_tag()}
    if download:
        headers["Content-Disposition"] = (
            f'attachment; filename="oo-source-qualification-{stamp}.json"'
        )
    return JSONResponse(report, headers=headers)


@router.post("/source-audit-selftest")
def source_audit_selftest(download: bool = Query(False)) -> JSONResponse:
    """Prove the auditor's PURE mechanism (flag_criteria / derive_status / should_auto_demote /
    region self-audit) — no DB, no network, no score. The load-bearing checks: the extraction-failure
    source is failing; an atypical-but-valid (terse-prose) source is NOT (never worse than watch);
    auto-demote is default-off and never fires on an allowlisted source; a small cohort gets no
    baseline. A regression reddens both this endpoint and CI. ``download=1`` returns a dated
    attachment."""
    from src.analytics.source_audit import run_source_audit_selftest

    log = run_source_audit_selftest()
    headers = {}
    if download:
        fname = f"oo-source-audit-selftest-{datetime.now().strftime('%Y%m%d')}.json"
        headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    return JSONResponse(log, headers=headers)
