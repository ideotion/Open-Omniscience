"""
AI-layer API: LLM keyword extraction into the SEPARATE AI store + a read-only lens.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

These endpoints READ articles from the main corpus and WRITE only to the AI-derived
``ai_keyword`` table in the MAIN DB (maintainer ruling 2026-06-18) — NEVER the trusted
``keyword_mentions`` index, which reads only ``articles.content``. The AI keywords are a
parallel, labelled, disposable lens: no score, full model provenance, unconfirmed until
a user curates.

Ollama is loopback (no network egress for generation), so — like the existing
summarize/translate/bulk endpoints — extraction is not behind the network-consent
popup; airplane mode (the kill switch) still refuses it at the client, surfaced as an
aborted run.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import LargeBinary, cast, delete, select, update
from sqlalchemy.orm import Session, defer

from src.ai_layer import store as ai_store
from src.ai_layer.jobs import ArticleWork, extract_for_articles
from src.api.detached_stream import detached
from src.api.llm import _label_model, active_model, get_llm_client
from src.database.models import AiCustomPrompt, Article, MergedRow
from src.database.session import get_db
from src.database.stand_in import (
    is_a_stand_in_article,
    not_a_stand_in_article,
    not_a_stand_in_article_id,
)
from src.llm.ollama import OllamaClient
from src.monitoring import live_ai, live_stats

router = APIRouter(prefix="/api/ai", tags=["ai"])

# UNCAPPED (maintainer 2026-06-20): the extractor runs over the WHOLE matched set. The run
# is a visible, abortable task-manager job, so the (slow) fan-out is the user's choice; an
# explicit positive `limit` is an optional bound, the default (<=0) means no cap.

_LENS_NOTE = (
    "AI-derived keywords — a separate, model-generated lens, NOT the trusted keyword "
    "index. Unconfirmed until you confirm them; nothing here feeds the main analytics."
)

# A custom-prompt's output_kind = the metadata TYPE; keep it a short, lowercase token so
# it reads cleanly as an AiKeyword.kind and carries no surprises.
_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_PROMPT_MAX = 4000


def _resolve_work(
    db: Session,
    *,
    article_ids: list[int] | None,
    query: str | None,
    source: str | None,
    language: str | None,
    start_date: str | None,
    end_date: str | None,
    cap: int | None,
    cut_out: dict | None = None,
) -> list[ArticleWork]:
    """Shared article selection (mirrors the analysis window): an explicit ``article_ids``
    set wins, else the search filters resolve the set. Returns ArticleWork snapshots for
    articles WITH content; raises 400/404 like the endpoints expect."""
    if article_ids:
        seen: set[int] = set()
        ids: list[int] = []
        for v in article_ids:
            if isinstance(v, int) and v not in seen:
                seen.add(v)
                ids.append(v)
        if cap is not None:
            ids = ids[:cap]
        by_id = {a.id: a for a in db.query(Article).filter(Article.id.in_(ids)).filter(not_a_stand_in_article()).all()}
        articles = [by_id[i] for i in ids if i in by_id]
    elif any([query, source, language, start_date, end_date]):
        from src.api.selection_cut import resolve_search

        # Row 1141 (R1065): a search past the text-search cap runs over every match when they fit, else says what it took.
        arts, _total, _cut = resolve_search(
            db, cap=cap, query=query, source=source, start_date=start_date, end_date=end_date, language=language,
        )
        articles = list(arts)
        if _cut is not None and cut_out is not None:
            cut_out.update(_cut)
    else:
        raise HTTPException(status_code=400, detail="Provide article_ids or a query/filter.")

    work = [
        ArticleWork(a.id, a.title or "(untitled)", a.content or "", a.language)
        for a in articles
        if a.content
    ]
    if not work:
        from src.api.selection_cut import cut_empty_refusal, refuses_as_cut

        if refuses_as_cut(cut_out):
            raise HTTPException(status_code=422, detail=cut_empty_refusal(cut_out))  # row 1141
        raise HTTPException(status_code=404, detail="No matching articles with content.")
    return work


class AiExtractRequest(BaseModel):
    article_ids: list[int] | None = None
    query: str | None = None
    source: str | None = None
    language: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    kind: str = "keyword"
    max_terms: int = 20
    model: str | None = None
    skip_existing: bool = True
    limit: int = 0  # 0 = no cap (process the whole matched set)
    # UI language CODE. Ruling 14 (2026-07-31): the built-in extraction prompt is
    # now written in the operator's language, so a French reader's article is not
    # indexed with English keywords. Unset falls back to the English body.
    ui_lang: str | None = None


@router.post("/keywords/extract")
def extract_keywords(
    req: AiExtractRequest,
    db: Session = Depends(get_db),
    client: OllamaClient = Depends(get_llm_client),
):
    """Extract salient keywords/entities for a matched article set with the local
    model, storing them in the ``ai_keyword`` table. Selection mirrors the analysis
    window: an explicit ``article_ids`` set wins, else the search filters resolve the
    set. Streams NDJSON honest progress (invariant #20)."""
    cap = req.limit if (req.limit and req.limit > 0) else None  # no explicit bound by default (2026-06-20)
    cut: dict = {}  # row 1141: filled when a search's best matches only are taken (said on the start and done lines)
    work = _resolve_work(
        db, article_ids=req.article_ids, query=req.query, source=req.source,
        language=req.language, start_date=req.start_date, end_date=req.end_date, cap=cap, cut_out=cut,
    )
    model = req.model or active_model()
    max_terms = max(1, min(req.max_terms or 20, 100))

    # Part B: the built-in extraction prompt is tunable (Settings → Models). An operator
    # override replaces _EXTRACT_SYSTEM; "" = the built-in. Recorded as a distinct
    # provenance version so a result's prompt is never ambiguous after an edit.
    from src.ai_layer.extract import EXTRACT_PROMPT_VERSION
    from src.config.app_settings import load_settings

    try:
        _override = (load_settings().llm_prompt_ai_keywords or "").strip()
    except Exception:  # noqa: BLE001 - a settings hiccup must not break extraction
        _override = ""
    # RULING 14 (2026-07-31): the BUILT-IN body is now the operator's language, so
    # this passes it explicitly rather than letting extract.py fall back to its
    # English constant. An operator override still wins verbatim and unversioned
    # by language -- it is their text, in their language, unchanged.
    from src.llm.prompts_i18n import prompt_for, prompt_version

    system = _override or prompt_for("ai_keywords", req.ui_lang)
    pv = ("ai-keywords-custom" if _override
          else prompt_version(EXTRACT_PROMPT_VERSION, req.ui_lang))

    # Visible in the task manager while it runs ("are keywords being extracted?").
    from src.monitoring import tasks as _bgtasks

    _tok = _bgtasks.register(
        "analytics", f"Extracting AI keywords · {len(work)} article(s)",
        detail=f"model {_label_model(model)}", total=len(work),
        label_i18n="Extracting AI keywords · {n} article(s)", label_vars={"n": len(work)},
        detail_i18n="model {model}", detail_vars={"model": _label_model(model)}, cancellable=True,
    )
    live_ai.follow(_tok, "keywords")

    def _stream():
        try:
            done = 0
            for event in extract_for_articles(
                work, client, model=model, kind=req.kind, max_terms=max_terms,
                skip_existing=req.skip_existing, system=system, prompt_version=pv,
            ):
                if isinstance(event, dict) and event.get("event") == "item":
                    done += 1
                    _bgtasks.update(_tok, done=done)
                if cut and isinstance(event, dict) and event.get("event") in ("start", "done"):
                    event = {**event, "cut": cut}  # row 1141: the run took a search's best matches only
                yield json.dumps(event, separators=(",", ":")) + "\n"
        finally:
            _bgtasks.finish(_tok)

    # The run outlives its tab (src/api/detached_stream.py): closing the browser no longer stops it; the task manager's Stop does.
    return StreamingResponse(detached(_stream(), _tok, name="oo-ai-extract"), media_type="application/x-ndjson",
        headers={"X-OO-Task": f"task:{_tok}"},  # the page's own Cancel stops the run through the task manager's Stop
    )


@router.get("/articles/{article_id}/keywords")
def article_ai_keywords(
    article_id: int,
    kind: str | None = None,
    confirmed_only: bool = False,
    db: Session = Depends(get_db),
) -> dict:
    """The AI-derived keywords stored for one article (the read-only lens).

    Returns an empty list when an article has no AI keywords yet — the ``ai_keyword``
    table always exists in the main DB, and a read never writes anything (evidence is
    RESOLVED here rather than persisted, precisely so that stays true).

    A stand-in article (the place-holder a salvage copy writes at a lost id) is not found, as it is by the reader: the keywords kept for it
    belong to a row that is no longer there."""
    if is_a_stand_in_article(db, article_id):
        raise HTTPException(status_code=404, detail=f"Article {article_id} not found.")
    rows = ai_store.keywords_for_article(
        db, article_id, kind=kind, confirmed_only=confirmed_only
    )
    # Resolve evidence against the stored copy NOW, so the three states below are facts
    # about a search that actually ran rather than inferences from a NULL column.
    evidence, has_text = ai_store.evidence_for_rows(db, article_id, rows)
    keywords = [
        {
            "id": r.id,
            "term": r.term,
            "kind": r.kind,
            "language": r.language,
            "model": r.model,
            "prompt_version": r.prompt_version,
            "confirmed": r.confirmed,
            # THREE STATES, never two. A deterministic read of your own copy, never a
            # model claim:
            #   `evidence`         -- the term occurs HERE in your stored copy;
            #   `evidence_absent`  -- the copy was searched and the term is not in it,
            #                         which is the INFORMATIVE case (the term was
            #                         inferred, translated, or invented);
            #   neither key        -- the stored copy has no text, so nothing could be
            #                         searched. That is not a weaker "not found", it is a
            #                         different fact, and collapsing it into one would
            #                         state a search that never happened.
            # Before this resolved at read time, every row written before the evidence
            # writer existed held NULL and rendered as "not found" -- a search nobody ran.
            **(
                {"evidence": evidence[r.id]}
                if r.id in evidence
                else ({"evidence_absent": True} if has_text else {})
            ),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return {
        "article_id": article_id,
        "count": len(keywords),
        "keywords": keywords,
        "note": _LENS_NOTE,
    }


class AiConfirmRequest(BaseModel):
    id: int
    confirmed: bool = True


@router.post("/keywords/confirm")
def confirm_ai_keyword(req: AiConfirmRequest, db: Session = Depends(get_db)) -> dict:
    """Curate the AI lens IN PLACE: confirm/unconfirm one AI keyword. The row stays
    AI-derived either way — a confirmed item never crosses into the trusted index."""
    ok = ai_store.set_confirmed(db, req.id, req.confirmed)
    if not ok:
        raise HTTPException(status_code=404, detail=f"AI keyword {req.id} not found.")
    db.commit()
    return {"id": req.id, "confirmed": req.confirmed, "ok": True}


# --------------------------------------------------------------------------- #
#  TENTATIVE keyword translation (Phase 4 of language-aware keywords): the
#  fallback for keywords no VERIFIED ring covers. Output is labelled unreliable,
#  cached, never written to any store, loopback-only; airplane mode refuses it.
# --------------------------------------------------------------------------- #
class AiTranslateItem(BaseModel):
    term: str
    language: str | None = None


class AiTranslateRequest(BaseModel):
    terms: list[AiTranslateItem]
    target_lang: str


_TRANSLATE_TENTATIVE_NOTE = (
    "AI-generated TENTATIVE translation — unreliable, not verified, never stored. The "
    "verified cross-language ring translation always takes precedence."
)


@router.post("/translate-keywords")
def translate_keywords_ep(
    req: AiTranslateRequest,
    client: OllamaClient = Depends(get_llm_client),
) -> dict:
    """Tentative LLM translations for the keywords a verified ring does NOT cover.

    Verified ring terms are skipped (the verified tier wins). Loopback-only (no
    network-consent popup, like the other Ollama paths), and loopback inference is
    allowed in airplane mode: the kill switch refuses only a non-loopback Ollama address
    (``OllamaClient._check_kill_switch``). When Ollama is not running, returns
    ``available: false`` with no translations and WITHOUT attempting a model call."""
    from src.ai_layer.translate import TRANSLATE_PROMPT_VERSION, translate_keywords

    tgt = (req.target_lang or "").strip().lower()
    base = {
        "source": "llm-tentative",
        "caveat": _TRANSLATE_TENTATIVE_NOTE,
        "prompt_version": TRANSLATE_PROMPT_VERSION,
    }
    if not tgt or len(tgt) > 3 or not tgt.isalpha():
        return {**base, "available": True, "translations": {}}
    if not client.is_available():  # Ollama not running -> no model call, no fabrication
        return {**base, "available": False, "translations": {}}
    items = [{"term": it.term, "language": it.language} for it in req.terms]
    translations = translate_keywords(client, items, tgt, model=active_model())
    return {**base, "available": True, "translations": translations}


class InterfaceLangIn(BaseModel):
    lang: str


@router.post("/interface-language")
def report_interface_language(req: InterfaceLangIn) -> dict:
    """The SPA reports its interface language (boot + every switch), so the background
    translation sweeps (S05-08) know which language to fill. Loopback, stores one small
    ``app_state`` row, never a model call. An invalid code is refused, never stored."""
    from src.ai_layer.translation_sweep import record_interface_lang

    stored = record_interface_lang(req.lang)
    if stored is None:
        raise HTTPException(status_code=400, detail="Not a language code.")
    return {"lang": stored}


@router.get("/interface-language")
def read_interface_language() -> dict:
    """The interface language a browser last reported, or ``null`` (R665). Read by the terminal panel, which runs with the browser
    closed and speaks the language the person chose. READ-ONLY: one key of the store, nothing written, measured or fetched; behind the
    same Origin and lock gates as every API route, so a locked app answers locked and the panel stays in its fallback language."""
    from src.ai_layer.translation_sweep import interface_lang

    return {"lang": interface_lang()}


@router.get("/translation-sweep")
def translation_sweep_status() -> dict:
    """Both translation sweeps' persisted state and the keyword head's last recorded
    coverage (what KPI K6 shows). Read-only; nothing is measured on this GET."""
    from src.ai_layer.translation_sweep import interface_lang, sweep_state, titles_shown
    from src.monitoring.kpi import read_sweep_coverage

    return {
        "interface_lang": interface_lang(),
        "keyword": sweep_state("keyword"),
        "titles": sweep_state("title"),
        "titles_shown": titles_shown(),
        "coverage": read_sweep_coverage(),
    }


# --------------------------------------------------------------------------- #
#  User-defined AI extractors (maintainer ask 2026-06-18) — a managed list of
#  custom prompts, each an EXTENSION of the built-in who/where/when extractors:
#  it declares an output_kind (the metadata TYPE) and its results are stored as
#  AiKeyword rows of that kind — the UNIFIED, prompt-related AI-metadata store.
#  Definitions are config (no AI output here). A prompt runs ON DEMAND (below) and,
#  per run_on_ingest, also automatically at ingest (that hook is a follow-up slice).
# --------------------------------------------------------------------------- #


def _prompt_dict(p: AiCustomPrompt) -> dict:
    return {
        "id": p.id,
        "label": p.label,
        "output_kind": p.output_kind,
        "prompt_text": p.prompt_text,
        "run_on_ingest": p.run_on_ingest,
        "enabled": p.enabled,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


class AiPromptIn(BaseModel):
    label: str
    output_kind: str
    prompt_text: str
    run_on_ingest: bool = False
    enabled: bool = True


def _validate_prompt(label: str, output_kind: str, prompt_text: str) -> tuple[str, str, str]:
    label = (label or "").strip()
    kind = (output_kind or "").strip().lower()
    text = (prompt_text or "").strip()
    if not label or len(label) > 80:
        raise HTTPException(status_code=422, detail="label is required (<= 80 chars).")
    if not _KIND_RE.match(kind):
        raise HTTPException(
            status_code=422,
            detail="output_kind must be a short lowercase token [a-z][a-z0-9_-] (<= 40).",
        )
    if not text or len(text) > _PROMPT_MAX:
        raise HTTPException(
            status_code=422, detail=f"prompt_text is required (<= {_PROMPT_MAX} chars)."
        )
    return label, kind, text


@router.get("/prompts")
def list_custom_prompts(db: Session = Depends(get_db)) -> dict:
    """The managed list of user-defined AI extractors (config; no AI output here)."""
    return {"prompts": _prompts(db), "note": _LENS_NOTE}


def _prompts(db: Session, prompt_id: int | None = None) -> list[dict]:
    """Every custom prompt, or one. The text columns are read as bytes: an imported row that holds no text must hide neither the
    list nor its own Edit and Delete (row 1512)."""
    p = AiCustomPrompt
    text_cols = [cast(c, LargeBinary) for c in (p.label, p.output_kind, p.prompt_text, p.created_at)]
    q = select(p.id, p.run_on_ingest.is_(True), p.enabled.is_(True), *text_cols).order_by(p.id)
    rows = db.execute(q if prompt_id is None else q.where(p.id == prompt_id)).all()
    prompts = []
    for pid, auto, enabled, *raw in rows:
        label, kind, text, created = (bytes(v or b"").decode("utf-8", "replace") for v in raw)
        try:
            at = datetime.fromisoformat(created).isoformat()
        except ValueError:
            at = None
        prompts.append({"id": pid, "label": label, "output_kind": kind, "prompt_text": text, "run_on_ingest": bool(auto),
                        "enabled": bool(enabled), "created_at": at})
    return prompts


@router.post("/prompts")
def create_custom_prompt(req: AiPromptIn, db: Session = Depends(get_db)) -> dict:
    label, kind, text = _validate_prompt(req.label, req.output_kind, req.prompt_text)
    p = AiCustomPrompt(
        label=label, output_kind=kind, prompt_text=text,
        run_on_ingest=bool(req.run_on_ingest), enabled=bool(req.enabled),
    )
    db.add(p)
    db.commit()
    return _prompt_dict(p)


@router.put("/prompts/{prompt_id}")
def update_custom_prompt(prompt_id: int, req: AiPromptIn, db: Session = Depends(get_db)) -> dict:
    if not _prompts(db, prompt_id):
        raise HTTPException(status_code=404, detail=f"Custom prompt {prompt_id} not found.")
    label, kind, text = _validate_prompt(req.label, req.output_kind, req.prompt_text)
    db.execute(update(AiCustomPrompt).where(AiCustomPrompt.id == prompt_id).values(
        label=label, output_kind=kind, prompt_text=text, run_on_ingest=bool(req.run_on_ingest), enabled=bool(req.enabled)))
    db.commit()
    return _prompts(db, prompt_id)[0]


@router.delete("/prompts/{prompt_id}")
def delete_custom_prompt(prompt_id: int, db: Session = Depends(get_db)) -> dict:
    if not _prompts(db, prompt_id):
        raise HTTPException(status_code=404, detail=f"Custom prompt {prompt_id} not found.")
    db.execute(delete(AiCustomPrompt).where(AiCustomPrompt.id == prompt_id))
    # Its id may be given to the next extractor made here, which no import brought.
    db.execute(delete(MergedRow).where(MergedRow.table_name == "ai_custom_prompt", MergedRow.row_id == prompt_id))
    db.commit()
    return {"id": prompt_id, "deleted": True}


class AiPromptRunRequest(BaseModel):
    article_ids: list[int] | None = None
    query: str | None = None
    source: str | None = None
    language: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    model: str | None = None
    max_terms: int = 20
    skip_existing: bool = True
    limit: int = 0  # 0 = no cap (process the whole matched set)


@router.post("/prompts/{prompt_id}/run")
def run_custom_prompt(
    prompt_id: int,
    req: AiPromptRunRequest,
    db: Session = Depends(get_db),
    client: OllamaClient = Depends(get_llm_client),
):
    """Run a user-defined extractor over a matched article set, storing its results as
    ``ai_keyword`` rows of the prompt's ``output_kind`` (the unified AI-metadata store) —
    NEVER the trusted index. Same selection + NDJSON streaming + task-manager visibility
    as the keyword extractor; provenance is recorded as ``custom:<id>``."""
    p = db.get(AiCustomPrompt, prompt_id, options=[defer(AiCustomPrompt.created_at)])  # a date that cannot be read stops no run
    if p is None:
        raise HTTPException(status_code=404, detail=f"Custom prompt {prompt_id} not found.")
    cap = req.limit if (req.limit and req.limit > 0) else None  # no explicit bound by default (2026-06-20)
    cut: dict = {}  # row 1141: filled when a search's best matches only are taken (said on the start and done lines)
    work = _resolve_work(
        db, article_ids=req.article_ids, query=req.query, source=req.source,
        language=req.language, start_date=req.start_date, end_date=req.end_date, cap=cap, cut_out=cut,
    )
    model = req.model or active_model()
    max_terms = max(1, min(req.max_terms or 20, 100))
    system, out_kind, pv, label = p.prompt_text, p.output_kind, f"custom:{p.id}", p.label

    from src.monitoring import tasks as _bgtasks

    _tok = _bgtasks.register(
        "analytics", f"AI: {label} · {len(work)} article(s)",
        detail=f"model {_label_model(model)}", total=len(work),
        label_i18n="AI: {label} · {n} article(s)", label_vars={"label": label, "n": len(work)},
        detail_i18n="model {model}", detail_vars={"model": _label_model(model)}, cancellable=True,
    )
    live_ai.follow(_tok, "prompts")

    def _stream():
        try:
            done = 0
            for event in extract_for_articles(
                work, client, model=model, kind=out_kind, max_terms=max_terms,
                skip_existing=req.skip_existing, system=system, prompt_version=pv,
            ):
                if isinstance(event, dict) and event.get("event") == "item":
                    done += 1
                    _bgtasks.update(_tok, done=done)
                if cut and isinstance(event, dict) and event.get("event") in ("start", "done"):
                    event = {**event, "cut": cut}  # row 1141: the run took a search's best matches only
                yield json.dumps(event, separators=(",", ":")) + "\n"
        finally:
            _bgtasks.finish(_tok)

    # The run outlives its tab (src/api/detached_stream.py): closing the browser no longer stops it; the task manager's Stop does.
    return StreamingResponse(detached(_stream(), _tok, name="oo-ai-prompt"), media_type="application/x-ndjson",
        headers={"X-OO-Task": f"task:{_tok}"},  # the page's own Cancel stops the run through the task manager's Stop
    )


# --------------------------------------------------------------------------- #
# B15: OPT-IN local-LLM language detection for articles STILL unknown after the
# offline detector. A THIRD, labelled "AI-derived · unreliable" language class in
# ai_keyword — NEVER Article.language / Article.detected_language. Detector-first,
# validated (garbage stores nothing), cancellable, visible in /api/jobs, never on
# the scrape hot path. Local loopback only; airplane mode refuses it at the client.
# --------------------------------------------------------------------------- #
from src.ai_layer.langdetect_llm import detect_for_articles, unknown_language_work  # noqa: E402
from src.database.session import session_scope  # noqa: E402
from src.jobs.background import PAUSED_UNTIL_NEXT_PASS, BackgroundJob, StartHeldForRestore, register_job  # noqa: E402

_LANGDETECT_LIMIT = 500  # per-BATCH bound (an internal chunk size, not a run cap — see below)

# 2026-07-24 field-feedback Session A §1: a run used to hard-abort into a benign-looking
# "done" the moment ANY LLMUnavailable fired mid-run -- and OllamaClient.generate() maps
# every httpx.HTTPError (including its own 120s per-call read timeout) to LLMUnavailable,
# so a single slow response silently ended a "continuous until none are left" run. These
# three knobs (env-tunable per the ruling) turn that into TRANSIENT retry-with-backoff
# instead: the run stays alive across up to _LANGDETECT_MAX_CONSECUTIVE_FAILURES abort
# episodes in a row, sleeping an exponential backoff between them, and only gives up
# (raising, so the job's outer state genuinely reads "error" -- never "done") once the
# backend has been down for that many consecutive attempts. A per-article LLMError
# (garbage output the model actually answered with) is unaffected -- that already stays a
# skip-and-tally inside detect_for_articles, never counted as a backend outage.
_LANGDETECT_MAX_CONSECUTIVE_FAILURES = int(os.getenv("OO_LANGDETECT_MAX_CONSECUTIVE_FAILURES", "10"))
_LANGDETECT_BACKOFF_BASE_S = float(os.getenv("OO_LANGDETECT_BACKOFF_BASE_S", "5"))
_LANGDETECT_BACKOFF_CAP_S = float(os.getenv("OO_LANGDETECT_BACKOFF_CAP_S", "60"))


def _langdetect_candidate_count(session) -> int:
    """Same predicate as unknown_language_work (without a limit): how many articles are
    the job's actual worklist right now. Counts only, no score — used as the continuous-mode
    progress bar's initial total estimate."""
    from sqlalchemy import func, or_, select

    from src.ai_layer.langdetect_llm import _already_labelled

    unset = lambda col: or_(col.is_(None), col == "")  # noqa: E731
    n = session.execute(
        select(func.count(Article.id)).where(
            unset(Article.language),
            unset(Article.detected_language),
            ~_already_labelled(),
            # the count and the worklist read ONE predicate: a stand-in is in neither, so a
            # library whose only unknown-language row is one starts no job after a scrape
            not_a_stand_in_article_id(Article.id),
        )
    ).scalar() or 0
    return int(n)


def _langdetect_state_path():
    from src.paths import data_dir

    return data_dir() / "langdetect_state.json"


def _save_langdetect_state(tally: dict) -> None:
    """Persist a small snapshot of the just-finished run (last-run tally, consecutive-
    failure count, terminal reason) so the status line stays honest about what happened
    even after an app restart -- the in-process BackgroundJob singleton resets to 'idle'
    with no history on every boot, but stored ai_keyword labels + this file survive it.
    Best-effort: a write failure must never take down the worker."""
    import json
    import time

    try:
        path = _langdetect_state_path()
        payload = {**tally, "saved_at": time.time()}
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - a state-file write must never crash the job
        pass


def _load_langdetect_state() -> dict | None:
    import json

    path = _langdetect_state_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a corrupt state file degrades to "no history"
        return None


def _langdetect_sleep_interruptible(seconds: float, ctx, *, step: float = 0.5) -> None:
    """Sleep up to ``seconds``, checking ``ctx.stopping`` every ``step`` so a cancel
    fired during a backoff wait is honoured promptly instead of blocking the full delay."""
    import time

    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if ctx.stopping:
            return
        time.sleep(min(step, end - time.monotonic()))


def _langdetect_worker(
    ctx, *, model: str | None = None, limit: int = _LANGDETECT_LIMIT, continuous: bool = False
) -> dict:
    """Detect a language label for articles the offline detector could not classify.
    Opt-in + cancellable; writes ONLY ai_keyword(kind=language). No-op (never a wall of
    failed events) when the local model is unavailable.

    ``continuous=False`` (the default) runs exactly ONE bounded batch of at most ``limit``
    articles, unchanged from before this option existed — the user re-triggers the job to
    continue the tail.

    ``continuous=True`` (maintainer ask 2026-07-23: "an on/off switch that allows for the
    continuous analysis of articles until none are left, or the leftovers are those articles
    whose languages could not be deduced") chains internal batches — each still capped at
    ``limit`` for bounded per-query cost — until the worklist genuinely comes back empty or
    the job is cancelled. Every attempted article id (whether it ended up stored, skipped,
    failed, or an unclassifiable "none") is tracked in an in-memory ``attempted`` set for the
    DURATION OF THIS RUN and excluded from every subsequent batch query via
    ``exclude_ids`` — without this, a "none" result writes no ai_keyword row, so the SAME
    newest-first unclassifiable articles would re-occupy every batch's query window forever
    and the rest of the backlog would never be reached. Once the query returns empty, every
    currently-unknown article has been attempted this run: whatever remains unlabelled in the
    DB at that point IS exactly the residue whose language could not be deduced.

    TRANSIENT-FAILURE RESILIENCE (2026-07-24, §1): a batch that aborts because the LOCAL
    model went unavailable mid-run (a timeout, a reload, a momentary hiccup) — as opposed to
    a genuine user cancel — is retried with an exponential backoff (never re-processing
    already-attempted articles, since ``attempted`` only grows on real per-article events)
    instead of ending the run. Only after ``_LANGDETECT_MAX_CONSECUTIVE_FAILURES`` such
    episodes IN A ROW does the worker give up — by RAISING, so the job's outer
    ``BackgroundJob`` state genuinely becomes ``error`` (never a benign-looking ``done``,
    visible to the generic task-manager list with no per-job special-casing needed)."""
    tally: dict = {"total": 0, "stored": 0, "skipped": 0, "failed": 0, "none": 0, "ran": False}
    # B3 (2026-07-24 Session B): resolves through the dual-backend seam (vLLM on a
    # GPU machine, Ollama otherwise -- RULED A12) instead of hardcoding Ollama, so
    # the concurrency win applies here too, not just to the HTTP bulk endpoint.
    from src.llm.backend import get_client_with_name
    from src.llm.concurrency import concurrency_for

    backend_name, client = get_client_with_name()
    workers = concurrency_for(backend_name)
    try:
        if not client.is_available():
            # Not airplane mode: the local model is LOOPBACK, and the kill switch refuses
            # only a non-loopback address (OllamaClient / VllmClient._check_kill_switch), so
            # an unavailable model here means the local AI is not running.
            tally["reason"] = "the local model is unavailable (the local AI is not running)"
            _save_langdetect_state(tally)
            return tally
    except Exception:  # noqa: BLE001
        tally["reason"] = "the local model is unavailable"
        _save_langdetect_state(tally)
        return tally
    mdl = model or active_model()
    bound = max(1, min(int(limit or _LANGDETECT_LIMIT), 5000))
    tally["ran"] = True

    # E-S3 (2026-08-01): the comparative bench's per-LABEL verdict for THIS model.
    # A VETO, never a licence -- it stops only labels the bench measured this model
    # getting wrong more often than right, and leaves every label the gold set never
    # covered exactly as it was. Absent bench => empty dict => byte-identical to before.
    from src.ai_layer.task_gates import current_task_gate

    answer_veto = current_task_gate("langdetect", model=mdl)
    tally["veto_labels"] = sorted(
        k for k, v in answer_veto.items() if (v or {}).get("active") is False
    )

    attempted: set[int] = set()
    done = 0
    consecutive_failures = 0
    with session_scope() as session:
        estimate_total = _langdetect_candidate_count(session)
    from src.jobs.background import Framed

    # The English line, plus its keyed frame for the task managers (click-through B19, Q5).
    ctx.set_progress(done=0, total=estimate_total, detail=Framed(f"model {_label_model(mdl)}", "model {model}", model=_label_model(mdl)))

    while True:
        if ctx.stopping:
            tally["aborted"] = True
            break
        with session_scope() as session:  # read the worklist, then release the session
            work = unknown_language_work(session, bound, exclude_ids=attempted)
        if not work:
            break  # nothing left to attempt this run (stored, or the undeducible residue)
        tally["total"] += len(work)
        transient_reason: str | None = None
        for event in detect_for_articles(
            work, client, model=mdl, should_stop=lambda: ctx.stopping, max_workers=workers,
            answer_veto=answer_veto,
        ):
            ev = event.get("event")
            if ev == "item":
                done += 1
                attempted.add(event["article_id"])
                st = event.get("status")
                if st in ("stored", "skipped", "failed", "none"):
                    tally[st] += 1
                elif st == "vetoed":
                    # Measured-and-wrong for this label: counted on its own, never
                    # folded into "none" (which means the model said nothing usable).
                    tally["vetoed"] = tally.get("vetoed", 0) + 1
                ctx.set_progress(
                    done=done, total=max(estimate_total, done), detail=f"{tally['stored']} labelled"
                )
            elif ev == "done" and event.get("aborted"):
                if ctx.stopping:
                    tally["aborted"] = True
                else:
                    transient_reason = event.get("reason") or "the local model is unavailable"

        if tally.get("aborted"):  # a real cancel -- stop immediately, no retry
            break

        if transient_reason is not None:
            consecutive_failures += 1
            if consecutive_failures >= _LANGDETECT_MAX_CONSECUTIVE_FAILURES:
                tally["remaining_unclassified"] = tally["none"]
                tally["consecutive_failures"] = consecutive_failures
                tally["error"] = (
                    f"stopped after {consecutive_failures} consecutive local-model failures "
                    f"({tally['stored']} stored, {tally['skipped']} skipped, "
                    f"{tally['none']} unclear so far): {transient_reason}"
                )
                _save_langdetect_state({**tally, "state": "error"})
                raise RuntimeError(tally["error"])
            backoff = min(
                _LANGDETECT_BACKOFF_BASE_S * (2 ** (consecutive_failures - 1)),
                _LANGDETECT_BACKOFF_CAP_S,
            )
            # This loop had the reason in its hand all along -- ``transient_reason`` is
            # the aborting event's own words -- and printed "local model hiccup" over
            # the top of it. The resolver's sentence (what to DO) takes precedence when
            # it has one; otherwise the event's own reason is far better than a symptom.
            from src.llm.activation import recover_backend
            from src.llm.backend import outage_detail, outage_reason

            _why = outage_reason()
            # See triage_job.py: a background run may bring its own backend up.
            _fix = recover_backend(_why)

            ctx.set_progress(
                detail=(
                    f"{outage_detail(_why, transient_reason, recovery=_fix)} — retrying in "
                    f"{backoff:.0f}s in case it comes back ({consecutive_failures}/"
                    f"{_LANGDETECT_MAX_CONSECUTIVE_FAILURES})"
                )
            )
            live_stats.bump("ai_retried")
            _langdetect_sleep_interruptible(backoff, ctx)
            continue  # retry: re-fetch the worklist (attempted[] already reflects progress)

        consecutive_failures = 0  # this batch made it through cleanly
        if not continuous:
            break
    tally["remaining_unclassified"] = tally["none"]
    # Row 1110: a run that stepped aside for an import is "paused" (it starts again with the next collection pass after the import),
    # never "cancelled".
    stopped_as = "paused" if getattr(ctx, "pausing_for_import", False) else "cancelled"
    _save_langdetect_state({**tally, "state": stopped_as if tally.get("aborted") else "done"})
    return tally


def _resume_langdetect_after_import() -> None:
    """Row 1110: the scheduler's run of this job paused for an import is started again by the scheduler's own ride-along
    (``advance_langdetect_auto_start``, every collection pass, which resumes when the import ends), with its own checks (the setting on,
    the model already serving, candidates left). Nothing is started here: no model backend is brought up by an import's end, and the
    other paused jobs (indexing for Insights) start first."""
    return None


_LANGDETECT_JOB = register_job(
    BackgroundJob(
        "ai-langdetect", "Detecting article languages (AI, unreliable)", _langdetect_worker,
        is_writer=True, cancellable=True,
        # Row 1110: the run the scheduler starts by itself pauses for an import at its next article (it reads ``ctx.stopping``) and
        # starts again after it; a run the operator starts (the route below, ``start_for_operator``) is waited for, never paused.
        resume_after_import=_resume_langdetect_after_import,
        paused_detail=PAUSED_UNTIL_NEXT_PASS,
    )
)


def advance_langdetect_auto_start(session) -> dict:
    """Scheduler ride-along (2026-07-24 §1, ruled default-ON): (re)start the CONTINUOUS
    language-detection job whenever it is idle, the operator setting
    ``ai_langdetect_auto`` is on, the local model is available, and there is at least one
    candidate. A cheap per-pass watchdog check — the job itself is a long-running,
    now-resilient BackgroundJob on its own thread (retries transient outages with
    backoff), so this need not fire more than once to drain a whole backlog over many
    future passes. Best-effort: never raises, mirrors the world-discovery/qualification
    ride-alongs (honest named skips, never a silent no-op)."""
    from src.config.app_settings import load_settings as load_app_settings

    if not load_app_settings().ai_langdetect_auto:
        return {"enabled": False}
    # PREEMPTION (2026-08-01 ruling 13): a user-initiated batch owns the model while
    # it runs. This ride-along is a background-AI ENTRY POINT, so it checks the SAME
    # hold the coordinator does -- the 2026-07-24 lesson is that a pause honoured by
    # only the main loop is silently incomplete, because every other way of starting
    # equivalent work walks straight past it.
    from src.ai_layer.coordinator import user_batch_active

    _hold = user_batch_active()
    if _hold["held"]:
        return {"enabled": True, "skipped": f"a user batch is running ({', '.join(_hold['holders'])})"}
    # Cheapest check first, and semantically the right one to lead with: if the job
    # is ALREADY running there is nothing to start, so no other probe is relevant.
    if _LANGDETECT_JOB.status().get("state") == "running":
        return {"enabled": True, "skipped": "already running"}
    # HARDWARE SUITABILITY GATE (2026-07-30, maintainer-ruled). An unattended
    # background sweep is exactly the case the ruling targets: without a dedicated
    # GPU (or Apple Silicon unified memory) it would saturate every core for hours.
    # DEFAULT-OFF, never a hard block -- the operator's explicit override
    # (Settings toggle / OO_LLM_ALLOW_IMPRACTICAL_HW=1) turns it back on, and the
    # skip is NAMED here and disclosed in the UI rather than being a silent no-op.
    # Placed BEFORE the model-availability probe (an HTTP call), so an unsuitable
    # machine is not asked to also go find a backend it should not be driving.
    # The MANUAL "Detect languages" button is deliberately NOT gated: an operator
    # asking for a bounded run on their own machine is a choice, not a background
    # cost imposed on them.
    try:
        from src.llm.backend import inference_capability

        hw = inference_capability()
        practical = hw["practical"]
    except Exception:  # noqa: BLE001 - never fail the scrape on a hardware probe
        # A probe that could not decide must not silently ENABLE an hours-long
        # background sweep -- but it must not invent a hardware verdict either.
        # Skip this pass and say exactly that; the next pass re-probes.
        return {"enabled": True, "skipped": "hardware: the suitability probe failed"}
    if not practical:
        return {"enabled": True, "skipped": f"hardware: {hw['reason']}"}
    try:
        # B3: gate on whichever backend is ACTUALLY resolved (vLLM on a GPU
        # machine, Ollama otherwise) -- not hardcoded Ollama, which would
        # wrongly skip auto-start on a GPU machine with vLLM up but no Ollama.
        from src.llm.backend import get_client_with_name

        _, _client = get_client_with_name()
        if not _client.is_available():
            # AND TRY TO FIX IT. Skipping was the whole of this branch, which made the
            # ride-along a watchdog that could only ever watch: on a machine whose
            # operator had chosen a backend and left the app running, nothing else in
            # the app starts one -- ``ensure_running`` had two callers and both are a
            # button. So this pass brings it up and the next one finds it serving,
            # instead of an unattended install waiting forever for a click.
            from src.llm.activation import recover_backend
            from src.llm.backend import outage_reason

            fix = recover_backend(outage_reason())
            note = str(fix.get("detail") or "").strip()
            return {
                "enabled": True,
                "skipped": note or "the local model is unavailable",
                "recovery": fix,
            }
    except Exception:  # noqa: BLE001 - never fail the scrape on an AI-layer check
        return {"enabled": True, "skipped": "the local model is unavailable"}
    if _langdetect_candidate_count(session) <= 0:
        return {"enabled": True, "skipped": "no unknown-language candidates"}
    try:
        _LANGDETECT_JOB.start(continuous=True)
    except StartHeldForRestore:
        return {"enabled": True, "skipped": "an import is running"}  # row 1110: its end starts it again
    except RuntimeError:
        return {"enabled": True, "skipped": "already running"}
    return {"enabled": True, "started": True}


class LangDetectBody(BaseModel):
    model: str | None = None
    limit: int | None = None
    continuous: bool = False


@router.post("/detect-language")
def ai_detect_language_start(body: LangDetectBody | None = None) -> dict:
    """Start the OPT-IN local-LLM language-detection job. Writes a THIRD 'AI-derived ·
    unreliable' language class into ai_keyword — never the authoritative or offline-deduced
    channels. Cancellable + visible in /api/jobs; never the scrape hot path. 409-free: returns
    the current status if a run is already in flight.

    ``continuous`` (default False) chains internal batches until the whole backlog is
    exhausted or the job is cancelled, instead of stopping after one bounded batch."""
    b = body or LangDetectBody()
    try:
        return {
            "started": True,
            "job": _LANGDETECT_JOB.start_for_operator(
                model=b.model, limit=b.limit or _LANGDETECT_LIMIT, continuous=b.continuous
            ),
        }
    except RuntimeError:
        return {"started": False, "job": _LANGDETECT_JOB.status()}


@router.get("/detect-language/status")
def ai_detect_language_status() -> dict:
    """Live status of the language-detection job (state, progress, and the final tally).

    When this process has never run the job (fresh boot — the in-process BackgroundJob
    singleton always starts 'idle' with no result) but a PREVIOUS process did, the
    persisted ``last_run`` snapshot (§1 item 3) is merged in additively so the status
    line stays honest about what happened instead of reading as blank/never-run."""
    st = _LANGDETECT_JOB.status()
    if st.get("state") == "idle" and not st.get("result"):
        persisted = _load_langdetect_state()
        if persisted:
            st = {**st, "last_run": persisted}
    return st


@router.post("/detect-language/cancel")
def ai_detect_language_cancel() -> dict:
    """Ask the running job to stop at its next article (cooperative; never kills a thread)."""
    _LANGDETECT_JOB.cancel()
    return _LANGDETECT_JOB.status()


@router.get("/detect-language/candidates")
def ai_detect_language_candidates(db: Session = Depends(get_db)) -> dict:
    """How many articles are the job's actual worklist — still unknown after the offline
    detector AND not yet AI-labelled (the SAME predicate as unknown_language_work, so the
    count falls as the job runs and reaches 0 when the reachable tail is done). Counts only,
    no score."""
    return {"candidates": _langdetect_candidate_count(db)}
