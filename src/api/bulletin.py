"""
The Bulletin API — generate, list, read and remove persisted editions.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Design record §2 (this namespace), §9 (the edition is the record), §13 (draft →
published; automation reaches a DRAFT, never a publication — the operator is the
byline).

LOCAL by construction: generating an edition reads the corpus and writes one JSON
file under data_dir. No network, so no consent gate. Layer A involves no model at
all; the narration layer, when it lands, runs on loopback.

Every route is gated on the same hardware predicate as the rest of the feature
(§3) — the gate reports its own reason and the standing override reveals it.
"""

from __future__ import annotations

import threading

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from src.database.session import get_db
from src.jobs.background import BackgroundJob, register_job
from src.monitoring.secret_scrub import http_detail

router = APIRouter(prefix="/api/bulletin", tags=["bulletin"])


def _narration_worker(ctx, **kwargs):
    from src.bulletin.narration_job import run_bulletin_narration_job

    return run_bulletin_narration_job(ctx, **kwargs)


#: §14: Layer B is a BackgroundJob with a persisted cursor, task-manager-visible,
#: abortable. Registered here beside the route that starts it — the house
#: convention, and one registration site rather than two that could disagree about
#: whether a run is cancellable.
#:
#: ``is_writer=False``: the only writes are the edition JSON on disk and the job's
#: own cursor file. Each story's evidence is read in its own short session, never
#: one held across hours of model calls.
_NARRATION_JOB = register_job(
    BackgroundJob(
        "bulletin-narration",
        "Bulletin narration (AI-derived, removable)",
        _narration_worker,
        is_writer=False,
        cancellable=True,
    )
)


def _require_gate() -> dict:
    """The DOCUMENT verdict, as a 403 with its reason rather than a bare refusal.

    Since the maintainer's 2026-09-07 answer to open question 4 this refuses only
    when the constant is flipped back to gate the document; on the ruled setting a
    machine that cannot run a model still gets every route here. The NARRATION
    verdict travels in the same payload and is enforced where narration is asked
    for — never by this function, because refusing a deterministic read for want of
    a GPU is exactly what the ruling removed.
    """
    from src.bulletin.gate import bulletin_available

    gate = bulletin_available()
    if not gate["available"]:
        raise HTTPException(status_code=403, detail=gate)
    return gate


@router.get("/availability")
def availability() -> dict:
    """Whether the Bulletin is available on this machine, and why.

    Deliberately NOT gated — a surface asking "should I draw this?" must get an
    answer, and the answer is the refusal itself. This is the one route that
    reports the gate instead of enforcing it.
    """
    from src.bulletin.gate import bulletin_available

    return bulletin_available()


@router.post("/generate")
def generate(
    cadence: str = Query("weekly", description="daily | weekly | monthly | trimester | semester | yearly"),
    persist: bool = Query(True, description="write the edition to disk"),
    narrate: bool = Query(False, description="add the removable narration layer"),
    db: Session = Depends(get_db),
) -> dict:
    """Build one edition over a closed period and (by default) persist it.

    The result is a DRAFT. Automation reaches a draft and stops: the operator is
    the byline, so nothing here publishes anything.

    Narration is OFF by default. With it off the edition is Layer A exactly —
    deterministic counts with their methods. With it on the same document gains a
    story block and a narration block, and nothing already there changes: that
    asymmetry is what makes the layer removable in practice rather than in a
    docstring.

    The document is regenerated FROM the persisted record rather than edited,
    which is what makes re-rendering or toggling a producer unable to change a
    number.
    """
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from src.bulletin.edition import build_edition
    from src.bulletin.period import resolve_period
    from src.bulletin.store import persist_edition

    gate = _require_gate()
    try:
        period = resolve_period(cadence)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from None

    # The narration verdict is the model one, not the document one. A machine below
    # the bar still builds the edition; asking it to narrate is refused HERE, before
    # a call is attempted, so the reason the operator reads is the hardware fact
    # rather than a connection error standing in for it.
    refusal = None if gate.get("narration_available") else gate.get("narration_reason")
    edition = build_edition(db, period, narrate=narrate, narration_refusal=refusal)
    edition["gate"] = gate
    if persist:
        try:
            path = persist_edition(edition, period)
            edition["filename"] = path.name
            edition["persisted"] = True
        except OSError as exc:
            # A generated edition that could not be written is still a real answer:
            # return it with the failure stated rather than losing the work to a 500.
            edition["persisted"] = False
            said = http_detail(exc, limit=300)
            # the class leads, once: a driver's text already is its class
            edition["persist_error"] = said if said.startswith(type(exc).__name__) else f"{type(exc).__name__}: {said}"
    else:
        edition["persisted"] = False
    return edition


@router.get("/editions")
def editions() -> dict:
    """Every persisted edition, newest covered period first."""
    from src.bulletin.store import list_editions

    _require_gate()
    rows = list_editions()
    return {
        "editions": rows,
        "count": len(rows),
        "method": "one JSON file per edition under data_dir()/bulletin/editions",
        "caveat": (
            "Editions ride the encrypted backup and are restored additively — an "
            "existing local edition is never overwritten by an imported one."
        ),
    }


@router.get("/editions/{filename}")
def edition(filename: str) -> dict:
    """One persisted edition, by its exact filename."""
    from src.bulletin.store import read_edition

    _require_gate()
    try:
        return read_edition(filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None
    except ValueError as exc:  # malformed JSON on disk — say so, never return {}
        raise HTTPException(
            status_code=500, detail=http_detail(exc, "edition unreadable: ")
        ) from None


def _scope_mismatch_detail(exc) -> dict:
    """The 409 body for a paused run that is not the one asked for: the refusal's words through the one scrub, then the run's own state
    (its cursor, the paused edition and the way out), which the job builds itself and which holds no exception text."""
    return {"reason": http_detail(exc), **exc.state}


def _narrate_introduction(explicit: bool | None) -> bool:
    """Whether a narration run also writes the opening (D2: opt-in, off by default).

    An explicit query value wins; otherwise the operator's setting decides, and an
    unreadable settings file means NO -- the default path never asks a model to write
    the first paragraph.
    """
    if explicit is not None:
        return bool(explicit)
    try:
        from src.config.app_settings import load_settings

        return bool(load_settings().bulletin_narrate_introduction)
    except Exception:  # noqa: BLE001
        return False


@router.post("/editions/{filename}/narrate")
def narrate_edition(
    filename: str,
    lang: str = Query("", description="the language to narrate in; blank = the model's default"),
    restart: bool = Query(
        False,
        description="discard a paused run and start this edition from the first unit",
    ),
    introduction: bool | None = Query(
        None,
        description=(
            "also let the model write the opening paragraph; omitted = the "
            "bulletin_narrate_introduction setting (off by default, ruling D2)"
        ),
    ),
    max_stories: int = Query(0, ge=0, le=200, description="0 = every story in the record"),
) -> dict:
    """Start (or RESUME) the narration of one persisted edition, as a background job.

    §14. Narration used to run inline inside ``/generate``, which is a multi-minute
    synchronous handler on a long run — the whole-server-freeze family this codebase
    has paid for three times. This returns immediately; the run is visible in the
    task manager, stoppable, and carries a PERSISTED CURSOR, so a restart resumes
    rather than starts over.

    RESUME IS THE DEFAULT. ``restart=true`` is the destructive reading and has to be
    asked for: a default that discards a paused run is indistinguishable from a
    resume at every layer above it, and the loss only surfaces as a progress bar
    back at zero.

    409 when a run is already in flight, and 409 with the cursor when a paused run
    is for a DIFFERENT edition — continuing that one would misreport what was
    narrated, and starting over would discard it, so neither is chosen silently.
    """
    from src.bulletin.narration_job import NarrationScopeMismatch
    from src.bulletin.store import read_edition

    gate = _require_gate()
    if not gate.get("narration_available"):
        # 403 with the hardware verdict, not a job that starts and refuses: the
        # operator asked for narration and the answer is about this machine.
        raise HTTPException(
            status_code=403,
            detail={
                "reason": gate.get("narration_reason"),
                "caveat": gate.get("narration_caveat"),
                "narration_available": False,
            },
        )
    try:
        read_edition(filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None

    try:
        return _NARRATION_JOB.start(
            filename=filename,
            language=lang or None,
            restart=bool(restart),
            introduction=_narrate_introduction(introduction),
            max_stories=int(max_stories) or None,
        )
    except NarrationScopeMismatch as exc:  # pragma: no cover - raised inside the worker
        raise HTTPException(status_code=409, detail=_scope_mismatch_detail(exc)) from None
    except RuntimeError as exc:
        # A run of this kind is already going. Return its status rather than a bare
        # refusal: the caller asked for narration and what they need to know is that
        # it is already happening, and how far along.
        raise HTTPException(
            status_code=409,
            detail={"reason": http_detail(exc), "status": _NARRATION_JOB.status()},
        ) from None


@router.get("/narration")
def narration_status() -> dict:
    """The narration run's live status and its PERSISTED account of itself.

    Two facts, not one. ``job`` is process-local and a restart erases it; ``run`` is
    the cursor on disk, which is what makes a multi-hour run's progress survive one
    — and the absence of a completion stamp there is the evidence that a run did not
    finish, so nothing ever writes one to mark a run handled.
    """
    from src.bulletin.narration_job import last_narration_run

    gate = _require_gate()
    return {
        "job": _NARRATION_JOB.status(),
        "run": last_narration_run(),
        "narration_available": gate.get("narration_available"),
        "narration_reason": gate.get("narration_reason"),
    }


@router.post("/narration/stop")
def narration_stop() -> dict:
    """Ask the narration run to stop at its next unit boundary.

    Cooperative: it never kills a thread. The cursor is already saved per unit, so
    stopping costs at most the unit in flight and starting again resumes from there.
    """
    _require_gate()
    _NARRATION_JOB.cancel()
    return {"stopping": True, "status": _NARRATION_JOB.status()}


@router.get("/editions/{filename}/review")
def review(filename: str) -> dict:
    """The edition as a set of decisions, with the evidence for each.

    Per §13 this shows, per sentence, whether it passed validation or fell back
    to a template — a sentence the operator can SEE was checked is a different
    thing from a paragraph labelled "validated".

    Read-only. Deciding happens by re-rendering with exclusions, never by editing
    the record.
    """
    from src.bulletin.review import review_view
    from src.bulletin.store import read_edition

    _require_gate()
    try:
        return review_view(read_edition(filename))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None


def _selection(exclude_sections: str, exclude_stories: str) -> dict:
    """Parse the operator's exclusions from two comma-separated query params."""
    return {
        "exclude_sections": [s for s in (exclude_sections or "").split(",") if s.strip()],
        "exclude_stories": [s for s in (exclude_stories or "").split(",") if s.strip()],
    }


@router.get("/editions/{filename}/ai-plan")
def ai_plan(
    filename: str,
    target_lang: str = Query("", description="also plan translating the named articles into this"),
    per_call_s: float = Query(
        0.0, description="seconds per model call MEASURED on this machine; 0 = unknown"
    ),
    concurrency: int = Query(1, ge=1, le=16, description="lanes the backend would run"),
) -> dict:
    """Phase 2, as a plan: what a local model would be asked to do for this edition.

    The maintainer's two-phase design puts this AFTER phase 1 exists — "an option
    appearing after phase 1 has been produced" — so it is computed from the
    persisted record rather than offered before there is anything to enhance. It is
    a read: pure arithmetic over the edition dict, no model, no DB, nothing started.

    ``per_call_s`` must be MEASURED on this machine (Settings → Advanced →
    Diagnostics → the LLM latency bench). Without it the plan reports the exact
    call count and refuses a duration, which is the honest answer on hardware
    nothing has timed.
    """
    from src.bulletin.store import read_edition
    from src.bulletin.worklist import ai_worklist

    _require_gate()
    try:
        edition = read_edition(filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None
    return ai_worklist(
        edition,
        target_lang=target_lang or None,
        per_call_s=per_call_s or None,
        concurrency=concurrency,
    )


@router.get("/editions/{filename}/export-privacy")
def export_privacy_route(
    filename: str,
    kind: str = Query("annexes", description="report | annexes | evidence"),
    full_text: bool = Query(False, description="for annexes: would the bundle carry full text (off by default, R703)"),
    exclude_sections: str = Query("", description="the same selection the export would use"),
    exclude_stories: str = Query(""),
    db: Session = Depends(get_db),
) -> dict:
    """What a READER of this export could see — the §18 enumeration.

    Owed before an artifact leaves the machine, and answered here so the operator
    meets it BEFORE the download rather than after. It is measured against the exact
    set of articles the export would carry, which is why it takes the same selection
    the render and annexes routes take: an enumeration over a different population
    would describe a file nobody is about to send.

    Read-only, and it decides nothing. Every item it lists is legitimate content
    that no filter over field names could tell from ordinary data — which is
    precisely why the mechanism is disclosure and not a scrubber.
    """
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from src.bulletin.annexes import assign_refs
    from src.bulletin.privacy import export_privacy
    from src.bulletin.review import apply_selection
    from src.bulletin.store import read_edition

    _require_gate()
    try:
        edition = read_edition(filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None

    edition = apply_selection(edition, **_selection(exclude_sections, exclude_stories))
    if kind == "evidence":
        # The evidence archive's population is the PERIOD, not the citations, and it
        # is resolved by the archive's own selector rather than a second copy of the
        # predicate — two copies is how two surfaces come to disagree about a number.
        from src.bulletin.period import resolve_period
        from src.bulletin.privacy import period_article_count  # noqa: F401  (documented seam)

        try:
            period = resolve_period(str((edition.get("period") or {}).get("cadence") or "weekly"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=http_detail(exc)) from None
        from src.bulletin.evidence import _period_article_ids

        ids = _period_article_ids(db, period)
    else:
        ids = [int(e["id"]) for e in assign_refs(edition)]

    try:
        return export_privacy(
            db, edition, kind=kind, article_ids=ids, full_text=bool(full_text)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from None


@router.get("/editions/{filename}/render")
def render_edition(
    filename: str,
    fmt: str = Query("html", description="html | markdown"),
    exclude_sections: str = Query("", description="comma-separated section keys to leave out"),
    exclude_stories: str = Query("", description="comma-separated story keys to leave out"),
    include_plan: bool = Query(False, description="append the phase-2 plan to the document"),
    target_lang: str = Query("", description="with include_plan: also plan translations"),
    lang: str = Query("en", description="the language to WRITE the document in"),
    ask_links: bool = Query(False, description="html opened inside the app: ask before a link leaves for the web"),
):
    """Render a persisted edition as a self-contained page or as Markdown.

    EVERY FIGURE COMES FROM THE RECORD, so re-rendering cannot change one. That is
    what makes toggling a producer a re-render rather than a re-computation, and it is
    why exclusions are applied HERE rather than written back — output is never
    hand-edited. The one thing rendering adds is the reference numbering, stamped onto
    the in-memory copy read from disk; it is deterministic and goes nowhere near the
    file.

    An exclusion is stated in the rendered document. The operator chooses what to
    publish, but a reader of a document that silently omits three of its seven
    sections has no way to know they are reading a selection.

    Published output carries EXTERNAL identity only — a local article id resolves
    to a different article on a recipient's install, so it never leaves here.

    ``include_plan`` appends phase 2 as a PLAN, clearly labelled as one. It takes no
    ``per_call_s``, deliberately: a duration is a measurement of THIS machine, and a
    rendered document travels — a recipient reading "about twelve minutes" would read
    it as a property of the work rather than of somebody else's hardware. The call
    count is exact and hardware-independent, so that is what the document states. The
    JSON route above is where a measured duration belongs, because it answers to the
    operator sitting in front of the machine it was measured on.
    """
    from fastapi.responses import HTMLResponse, PlainTextResponse

    from src.bulletin.i18n import Translator
    from src.bulletin.render import render
    from src.bulletin.review import apply_selection
    from src.bulletin.store import read_edition

    _require_gate()
    try:
        edition = read_edition(filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None

    edition = apply_selection(edition, **_selection(exclude_sections, exclude_stories))

    if include_plan:
        # AFTER the selection, never before: the plan describes the work for the
        # document as it will be published, so a section the operator excluded must
        # not appear in it as work to do. In memory only — the plan is derived FROM
        # the record and never becomes part of it.
        from src.bulletin.worklist import ai_worklist

        edition["ai_worklist"] = ai_worklist(edition, target_lang=target_lang or None)

    # ONE translator for the whole document, so its report describes exactly this
    # render. A locale with no catalog is not an error: the document comes out in
    # English and says at the top that it did, which is a better answer than refusing
    # to produce a bulletin over a missing translation.
    tr = Translator(lang)
    try:
        text = render(edition, fmt, tr=tr)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from None

    # The DOWNLOADED name is the report's own, not the record's: the record is
    # `20260810-OOS-weekly-<id>.json` and the document an operator keeps is
    # `20260811_OOS_Bulletin_Weekly.md` — the day the bulletin was created, matching
    # the annexes ZIP beside it.
    stem = _bundle_stem(edition, filename)
    # The language and its coverage travel as headers too, so a caller learns what it
    # got without parsing the prose — and so a UI can say "written in French, 142 of
    # 180 sentences" rather than leaving the operator to notice the English.
    rep = tr.report()
    lang_headers = {
        "X-OO-Language": rep["language"],
        "X-OO-Language-Translated": str(rep["translated"]),
        "X-OO-Language-Strings": str(rep["strings_seen"]),
    }
    if (fmt or "").strip().lower() == "html":
        if ask_links:
            text = _ask_before_links(text, lang)
        return HTMLResponse(
            text,
            headers={"Content-Disposition": f'inline; filename="{stem}.html"', **lang_headers},
        )
    return PlainTextResponse(
        text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{stem}.md"', **lang_headers},
    )


def _ask_before_links(page: str, lang: str) -> str:
    """The rendered page with the readers' external-link confirm (row 1330, invariant #7), for the tab the app opens.

    Never in what the app downloads: only this tab asks for it (``ask_links``). A copy kept with the browser's own Save
    names the script, and its links open unasked when the script was not saved beside it, as they always did. The two sentences are
    the interface's own (src/static/locales), written in the document's language: the app's i18n engine would
    re-translate the document around them."""
    import html
    import json
    import re
    from pathlib import Path

    code = re.split(r"[-_]", (lang or "en").strip().lower())[0]
    cat: dict = {}
    if re.fullmatch(r"[a-z]{2,3}", code):
        try:
            cat = json.loads((Path(__file__).resolve().parents[1] / "static" / "locales" / f"{code}.json")
                             .read_text(encoding="utf-8"))
        except (OSError, ValueError):   # no such interface language: English, never an unasked link
            cat = {}
    question = "Open an EXTERNAL site on the public web?"
    note = ("This leaves your local copy and makes a live request from your machine — the site may see your visit. "
            "Continue?")
    said = [html.escape(cat.get(k) or k, quote=True) for k in (question, note)]
    page = page.replace("</head>", '<script src="/static/ext-confirm.js" defer></script></head>', 1)
    return page.replace("<body>", f'<body data-ext-question="{said[0]}" data-ext-note="{said[1]}">', 1)


def _ordinal(edition: dict, filename: str) -> int:
    """Which bulletin of its creation day this is.

    ``list_editions()`` reads the filename for the cadence but the creation date lives
    INSIDE each record, so the siblings' ``generated_at`` has to be read. Only the
    same-cadence editions are opened: nothing else can share a stem, so nothing else
    can affect the position. That keeps a click-time read bounded to the editions that
    could actually collide rather than to the whole directory.
    """
    from src.bulletin.annexes import edition_ordinal
    from src.bulletin.store import list_editions, read_edition

    mine = str((edition.get("period") or {}).get("cadence") or "").strip().lower()
    siblings: list[dict] = []
    for row in list_editions():
        name = row.get("filename")
        if not name or str(row.get("cadence") or "").lower() != mine:
            continue
        try:
            rec = edition if name == filename else read_edition(name)
        except (FileNotFoundError, ValueError):
            # An unreadable sibling cannot be named either, so it cannot occupy a
            # position. Skipped rather than guessed at.
            continue
        siblings.append(
            {
                "filename": name,
                "cadence": mine,
                "generated_at": rec.get("generated_at"),
            }
        )
    return edition_ordinal(filename, siblings)


def _bundle_stem(edition: dict, filename: str) -> str:
    from src.bulletin.annexes import bundle_stem

    return bundle_stem(edition, ordinal=_ordinal(edition, filename))


@router.get("/editions/{filename}/annexes")
def annexes(
    filename: str,
    full_text: bool = Query(
        False,
        description=(
            "carry each article's whole stored text -- off by default (R703): with it on, "
            "the bundle redistributes publishers' text"
        ),
    ),
    exclude_sections: str = Query("", description="the same selection the report was rendered with"),
    exclude_stories: str = Query(""),
    lang: str = Query("en", description="the language the REPORT was written in"),
    db: Session = Depends(get_db),
):
    """The report's annexes as a ZIP: one Markdown file per cited article, plus a
    contents page.

    THE SELECTION MUST MATCH THE REPORT. The reference numbers are assigned over the
    document as it will be published, so a bundle built without the operator's
    exclusions would number a different set — `[0007]` in the report would open the
    wrong article, which is worse than no annexes at all. The same two query params
    the render route takes are therefore taken here, and the frontend sends both to
    both.

    This is NOT the evidence archive. That one writes every article in the period to
    a directory on this machine so the counts can be recomputed, and is measured in
    gigabytes. This is the citation set of one document, small enough to download.
    """
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from fastapi.responses import Response

    from src.bulletin.annexes import build_annexes
    from src.bulletin.review import apply_selection
    from src.bulletin.store import read_edition

    _require_gate()
    try:
        edition = read_edition(filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None

    ordinal = _ordinal(edition, filename)
    edition = apply_selection(edition, **_selection(exclude_sections, exclude_stories))
    # ``lang`` is the language the REPORT was written in. The annexes are English, so
    # passing it through is not a translation — it is what lets the contents page SAY
    # the two differ instead of leaving a reader to wonder whether something broke.
    out = build_annexes(
        db, edition, ordinal=ordinal, full_text=bool(full_text), report_lang=lang
    )
    return Response(
        content=out["data"],
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{out["filename"]}"',
            # The counts a caller cannot read out of a binary body, so a UI can say
            # what it just handed the operator instead of only that it finished.
            "X-OO-Annex-Articles": str(out["articles"]),
            "X-OO-Annex-Files": str(out["files"]),
        },
    )


@router.post("/editions/{filename}/publish")
def publish(
    filename: str,
    exclude_sections: str = Query(""),
    exclude_stories: str = Query(""),
) -> dict:
    """Mark an edition published, recording the operator's selection with it.

    §13: automation reaches a DRAFT and stops. This route is the operator's act —
    it is what makes them the byline rather than the machine.

    The stamp APPENDS to the edition's state history rather than overwriting it,
    so an edition published, revised and republished can still say what happened
    and when. The selection is recorded alongside, because "what was published" is
    not answerable from a document showing only what survived it.
    """
    from src.bulletin.review import apply_selection
    from src.bulletin.store import mark_published, read_edition

    _require_gate()
    sel = _selection(exclude_sections, exclude_stories)
    try:
        edition = read_edition(filename)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None

    recorded = (apply_selection(edition, **sel)).get("selection") or {}
    recorded.update(sel)
    try:
        out = mark_published(filename, selection=recorded)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="no such edition") from None
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=http_detail(exc, "could not stamp the edition: ")
        ) from None
    return {
        "filename": filename,
        "state": out.get("state"),
        "published_at": out.get("published_at"),
        "state_history": out.get("state_history") or [],
        "selection": recorded,
    }


#: One evidence archive written at a time: two writes into one folder share the temp and the final
#: name, so the second would truncate or remove the first's file mid-write.
_EVIDENCE_WRITE = threading.Lock()


def _evidence_dest(dest: str) -> str:
    """The archive's destination as an ABSOLUTE path, ``~`` expanded; refused when empty or relative.

    A relative path or an empty one resolved against the server's working directory -- a folder the
    operator never named -- and ``~`` was never expanded, so ``~/x`` read as "cannot be written".
    """
    import os

    raw = (dest or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="name the folder to write the archive into")
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        raise HTTPException(status_code=400, detail="the folder must be a full path, starting from the top of the disk")
    return os.path.normpath(path)


@router.post("/evidence/plan")
def evidence_plan_route(
    cadence: str = Query("weekly"),
    dest: str = Query("", description="destination directory on THIS machine"),
    db: Session = Depends(get_db),
) -> dict:
    """What an evidence archive for this period would contain — before writing it.

    The article count is exact; the size is an estimate and says so. This step
    exists because the archive holds the period's articles in full, which can be
    large, and because it is PLAINTEXT leaving an encrypted store — a decision the
    operator makes with the real numbers in front of them, not after the fact.
    """
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from src.bulletin.evidence import evidence_plan
    from src.bulletin.period import resolve_period

    _require_gate()
    try:
        period = resolve_period(cadence)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from None
    return evidence_plan(db, period, dest=_evidence_dest(dest) if (dest or "").strip() else None)


@router.post("/evidence/build")
def evidence_build_route(
    cadence: str = Query("weekly"),
    dest: str = Query(..., description="destination directory on THIS machine"),
    edition_file: str = Query("", description="an existing edition; omit to build a fresh one"),
    plaintext_ack: bool = Query(False, description="the caller showed the plain-text warning (the plan's disclosure)"),
    db: Session = Depends(get_db),
) -> dict:
    """Write the evidence archive to a directory on this machine.

    Server-side destination, never a browser download: the archive can be the size
    of a period of the corpus, which is not something to push through a tab. Same
    shape as the large-data folder backup, for the same reason.
    """
    from src.analytics.split_gate import refuse_when_split

    refuse_when_split()  # R1046 (row 1090): covers every part of the library or is not made
    from src.bulletin.period import resolve_period

    _require_gate()
    try:
        period = resolve_period(cadence)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from None
    # The archive is the period's articles in PLAIN TEXT out of an encrypted store. The panel
    # shows that warning with the plan's numbers before Write is possible; this flag makes the
    # same hold for any caller, the #14f consent pattern.
    if not plaintext_ack:
        raise HTTPException(
            status_code=400,
            detail="the archive is plain text; send plaintext_ack=true once that has been shown to the operator",
        )
    dest = _evidence_dest(dest)
    # Taken before the edition is built, so a refused second write does no work at all.
    if not _EVIDENCE_WRITE.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="an evidence archive is already being written; wait for it to finish")
    try:
        return _evidence_build_locked(db, period, dest, edition_file)
    finally:
        _EVIDENCE_WRITE.release()


def _evidence_build_locked(db: Session, period, dest: str, edition_file: str) -> dict:
    from src.bulletin.evidence import build_evidence_archive
    from src.bulletin.facts import layer_a
    from src.bulletin.store import read_edition

    if edition_file:
        try:
            edition = read_edition(edition_file)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="no such edition") from None
    else:
        edition = layer_a(db, period)

    try:
        return build_evidence_archive(db, edition, period, dest)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from None
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=http_detail(exc, "could not write the archive: ")
        ) from None


@router.delete("/editions/{filename}")
def remove_edition(filename: str) -> dict:
    """Delete one persisted edition.

    An edition is a record, so removing one is the operator's call and nothing
    else's — no retention policy prunes them behind your back.
    """
    from src.bulletin.store import delete_edition

    _require_gate()
    if not delete_edition(filename):
        raise HTTPException(status_code=404, detail="no such edition")
    return {"deleted": filename}
