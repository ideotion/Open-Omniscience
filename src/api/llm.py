"""
Local LLM API -- DUAL BACKEND (Ollama + vLLM, HTTP only).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Endpoints are synchronous (`def`) so blocking httpx calls run in the threadpool.
If the active backend is unreachable or the model isn't loaded, these return
HTTP 503 with a clear message -- never a fabricated result. LLM outputs are
persisted with provenance (model + prompt version + timestamp) as
ArticleAnalysis rows.

DUAL BACKEND (B1, 2026-07-24 field-feedback Session B, RULED A12): inference
calls (generate/summarize/translate/synthesize/bulk) resolve through
``get_llm_client()`` to whichever backend is ACTIVE -- vLLM on a GPU machine
with an installed, running server (concurrency, B3), Ollama otherwise (KEPT
for the CPU-only fleet, never dropped). Ollama-ONLY management operations
(pull/remove/the installed-models catalog/the binary installer) always use
``get_ollama_client()`` regardless of which backend is active for inference.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Generator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.types import Receive, Scope, Send

from src.analytics.quarantine_scope import deleting_ids_select
from src.api.search_refusal import search_query_http_error
from src.database.fts import MAX_CANDIDATES, SearchQueryError, search_ids
from src.database.models import Article, ArticleAnalysis
from src.database.session import get_db
from src.database.stand_in import not_a_stand_in_article
from src.llm.backend import LlmBackend
from src.llm.ollama import (
    CATALOG_AS_OF,
    DEFAULT_MODEL,
    DEFAULT_VLLM_MODEL,
    MINISTRAL_HF,
    MINISTRAL_SUGGESTION,
    LLMError,
    LLMUnavailable,
    OllamaClient,
    shown_address,
)
from src.llm.prompts_i18n import PROMPTS as _PROMPTS
from src.monitoring import live_ai, live_stats
from src.monitoring.secret_scrub import http_detail, log_failure

_LOG = logging.getLogger(__name__)

router = APIRouter(prefix="/api/llm", tags=["llm"])

# Prompt versions are part of provenance: bump when a default prompt changes.
# v2 (2026-06-17): tighter, honesty-first prompts — language pin, attribution guard,
# per-claim citations + single-source flag for synthesis (see _build_prompting).
SUMMARY_PROMPT_VERSION = "summary-v2"
# The English bodies live in ONE place (src/llm/prompts_i18n) alongside their
# eleven translations, so a copy here could never silently fork from them. The
# names are kept: they are the honest default for any path with no UI language
# to select with, and several tests + the prompt-editor endpoint refer to them.
_SUMMARY_SYSTEM = _PROMPTS["summary"]["en"]

TRANSLATE_PROMPT_VERSION = "translate-v2"
_TRANSLATE_SYSTEM = _PROMPTS["translate"]["en"]

# Keep prompts within a small CPU model's context. E-S4 (2026-08-01): no longer used
# to CUT user-asked work -- `src.ai_layer.context` sizes the budget from the configured
# window and the never-truncate paths chunk instead. Kept as the module's own default
# and because the synthesis path (a deliberately bounded multi-article excerpt set,
# not one article) still bounds its excerpts by it.
_MAX_CHARS = 6000

_ollama_client: OllamaClient | None = None


def get_ollama_client() -> OllamaClient:
    """Dependency returning a shared OllamaClient SPECIFICALLY — for Ollama-only
    management operations (pull/remove/the installed-models catalog) that have
    no vLLM analog, regardless of which backend is currently ACTIVE for
    inference (``get_llm_client``, which may resolve to vLLM on a GPU machine).
    A pull/remove is always an Ollama-process action; routing it through the
    active-backend dependency would try to ``.pull()`` a ``VllmClient``, which
    has no such method — this dependency exists precisely to avoid that."""
    global _ollama_client
    if _ollama_client is None:
        _ollama_client = OllamaClient()
    return _ollama_client


def _stored_backend_override() -> str | None:
    try:
        from src.config.app_settings import load_settings

        s = load_settings()
        return s.llm_backend if s.llm_backend != "auto" else None
    except Exception:  # noqa: BLE001 - a settings hiccup must not break inference
        return None


def get_llm_client():
    """Dependency returning the shared client for the ACTIVE backend (overridable
    in tests via ``app.dependency_overrides``).

    DUAL BACKEND (B1, 2026-07-24 field-feedback Session B, RULED A12): resolves
    through ``src.llm.backend.get_client()`` — vLLM when a GPU + an installed,
    running vLLM server are present, Ollama otherwise (never dropped, never a
    silent replacement). ``VllmClient``/``OllamaClient`` are structurally
    interchangeable (``LlmBackend``), so every call site below (summarize/
    translate/synthesize/bulk) works against either backend unchanged."""
    from src.llm.backend import get_client

    return get_client(backend=_stored_backend_override())


def get_llm_client_with_name() -> tuple[str, "LlmBackend"]:
    """Like ``get_llm_client`` but also returns the resolved backend NAME (B3):
    a batch consumer (bulk summarize/translate) uses it to pick the right
    concurrency ceiling — ``concurrency_for("vllm")`` vs. ``concurrency_for
    ("ollama")`` — without re-running GPU/vLLM/Ollama detection a second time."""
    from src.llm.backend import get_client_with_name

    return get_client_with_name(backend=_stored_backend_override())


def active_model(backend: str | None = None) -> str:
    """The operator's chosen default model for the ACTIVE backend — the STORED
    UI setting (Ollama: maintainer Q10; vLLM: B1.4) if set, else a backend-aware
    fallback. A per-request ``model`` still overrides it. Never fatal: any
    settings/resolution hiccup falls back to the Ollama DEFAULT_MODEL.

    PASS ``backend`` WHEN THE CALLER ALREADY KNOWS IT. The two backends consume
    different artifacts — an Ollama GGUF tag and a Hugging Face safetensors repo id —
    so a model name is only meaningful next to the backend it was chosen for. Letting
    this re-resolve independently means the model and the client are two answers to one
    question, and they can differ: by a stale setting, or simply because vLLM died
    between the two calls. The field saw the result as *"Model
    'mistralai/Ministral-3-3B-Instruct-2512' is not installed. Run: ollama pull
    mistralai/Ministral-3-3B-Instruct-2512"* — an HF repo id handed to Ollama, which
    then correctly reported it had no such model while the right one sat installed.
    """
    try:
        from src.llm.backend import resolve_backend

        if backend is None:
            backend = resolve_backend()["backend"]
        from src.config.app_settings import load_settings

        s = load_settings()
        if backend == "vllm":
            if s.llm_model_vllm:
                return s.llm_model_vllm
            # vLLM serves exactly ONE model at a time (unlike Ollama's catalog) —
            # ask the running server what it was started with, rather than
            # guessing a name it may not recognise.
            try:
                from src.llm.vllm_client import VllmClient

                served = VllmClient(timeout=3.0).list_installed()
                if served:
                    return served[0]
            except Exception:  # noqa: BLE001 - a probe hiccup falls through honestly
                pass
            # NEVER DEFAULT_MODEL here: that is an OLLAMA TAG, and vLLM cannot resolve
            # one — the two backends consume different artifacts (GGUF tag vs HF
            # safetensors repo) and their quantisation vocabularies do not translate.
            # Before DEFAULT_VLLM_MODEL existed this path handed vLLM a name it could
            # never serve, so the fallback silently produced a guaranteed failure.
            return DEFAULT_VLLM_MODEL
        return s.llm_model or DEFAULT_MODEL
    except Exception:  # noqa: BLE001 - a settings hiccup must not break inference
        return DEFAULT_MODEL


def _llm_settings():
    """The stored app settings, or None if unreadable (never fatal)."""
    try:
        from src.config.app_settings import load_settings

        return load_settings()
    except Exception:  # noqa: BLE001 - settings must never break inference
        return None


def _effective_keep_alive() -> str | None:
    """How long Ollama keeps the model loaded after a call (stored UI setting)."""
    s = _llm_settings()
    return s.llm_keep_alive if s else None


def _apply_target(template: str, target: str) -> str:
    """Insert the target language into a translate prompt. The built-in default uses a
    ``{target}`` placeholder; a custom prompt without one gets an explicit instruction
    appended (so the target is always conveyed, whatever the operator wrote)."""
    if "{target}" in template:
        return template.replace("{target}", target)
    return f"{template}\n\nTranslate into {target}."


# A short, IN-LANGUAGE directive appended to the summary/synthesis system prompt so a
# small model RELIABLY writes its answer in the UI language (maintainer 2026-06-21: a
# weak model often echoed the SOURCE language despite the English "{language}" pin).
# Keyed by UI language code; the instruction is written natively in that language so the
# operative command is in the same language we want the output in. (We keep the tuned
# English prompt BODY — translating multi-sentence instructions across 12 languages risks
# DEGRADING a weak model's compliance; forcing the OUTPUT language is the reliable win.)
_NATIVE_DIRECTIVE = {
    "en": "Write your entire response in English.",
    "fr": "Rédige l'intégralité de ta réponse en français.",
    "de": "Schreibe deine gesamte Antwort auf Deutsch.",
    "es": "Escribe toda tu respuesta en español.",
    "pt": "Escreve toda a tua resposta em português.",
    "it": "Scrivi tutta la tua risposta in italiano.",
    "nl": "Schrijf je volledige antwoord in het Nederlands.",
    "ru": "Напиши весь ответ на русском языке.",
    "ar": "اكتب إجابتك كاملةً باللغة العربية.",
    "zh": "请用中文写出全部回答。",
    "ja": "回答はすべて日本語で書いてください。",
    "hi": "अपना पूरा उत्तर हिन्दी में लिखें।",
    "bn": "আপনার সম্পূর্ণ উত্তর বাংলায় লিখুন।",
    "id": "Tulis seluruh jawabanmu dalam bahasa Indonesia.",
}


def _version_with_method(prompt_version: str, method: dict) -> str:
    """Record a CHUNKED run in the stored provenance.

    ``prompt_version`` is String(50), and the suffix is short by design. A single-call
    run is left untouched, so nothing about existing rows or the common path changes;
    only a run whose METHOD differed says so."""
    mode = (method or {}).get("mode")
    parts = int((method or {}).get("parts") or 1)
    if mode not in ("chunked", "hierarchical") or parts <= 1:
        return prompt_version
    combined = f"{prompt_version}+{mode}-{parts}"
    # The column is String(50) and this string is ALSO value-bearing: the translation
    # target language lives after the colon. Truncating into it would corrupt the
    # target rather than merely lose the method note, so on overflow the method note
    # is the thing dropped -- the response still carries it in full.
    return combined if len(combined) <= 50 else prompt_version


def _configured_num_ctx() -> int | None:
    """The operator's configured context window, or None (settings are advisory here)."""
    try:
        s = _llm_settings()
        return getattr(s, "llm_max_context_length", None) if s else None
    except Exception:  # noqa: BLE001 - settings are advisory here
        return None


#: ``num_ctx`` not given: read it from the settings.
_READ_NUM_CTX: Any = object()


def _user_text_budget(text: str, num_ctx: Any = _READ_NUM_CTX) -> tuple[int, str]:
    """How much article text fits one call, and which script it is written in.

    Reads the operator's configured context window (unless the caller read it already: a queued run reads it once, so its
    generation thread never opens the settings store); with none set this returns the pre-E-S4 constant, so nothing about a
    default install changes."""
    from src.ai_layer.context import dominant_script, text_budget_chars

    script = dominant_script(text or "")
    if num_ctx is _READ_NUM_CTX:
        num_ctx = _configured_num_ctx()
    return text_budget_chars(num_ctx, script), script


#: Paired markdown emphasis a model wraps a heading or a lead in. Deliberately ONLY
#: the doubled forms: a lone ``*`` is a footnote marker in real prose and a lone ``_``
#: appears inside identifiers, so stripping those would damage text rather than clean
#: it. Requires a non-space, non-marker character at each inner edge, so ``** **`` and
#: a stray ``**`` with no partner are both left exactly as they arrived.
_MD_EMPHASIS = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", re.S)


def strip_markdown_emphasis(text: str) -> str:
    """Return ``text`` with paired ``**``/``__`` emphasis unwrapped, content intact.

    WHY THIS EXISTS. The default model wraps headlines in ``**bold**`` — measured at
    50% of vLLM answers and 64% of Ollama answers across a 48-item field translation
    probe (2026-08-12). Nothing renders that: a stored translation is escaped into the
    reader, so the asterisks reach the page literally, and the corpus ends up holding
    punctuation the source never had. The article's own text is plain, so any markdown
    in a translation of it was invented by the model.

    A STRIP RATHER THAN A PROMPT LINE, deliberately. The translate prompt is tuned and
    ships in twelve languages; adding "no markdown" to it is twelve edits that a small
    model may ignore anyway, and would leave the corpus dependent on compliance. This
    is language-independent and cannot be ignored.

    Idempotent, and byte-identical for text that carries no emphasis — which is the
    property that matters most here, since it runs over every translation the app
    stores. Nested pairs unwrap in one pass because the regex is applied repeatedly
    until it stops changing anything.
    """
    if not text or ("**" not in text and "__" not in text):
        return text
    for _ in range(4):  # bounded: nesting deeper than this is not real prose
        out = _MD_EMPHASIS.sub(r"\2", text)
        if out == text:
            break
        text = out
    return text


def _cleaned(text: str, method: dict) -> tuple[str, dict]:
    """Apply the markdown strip and SAY whether it changed anything.

    Disclosed rather than silent for the ordinary reason: the stored text is no longer
    verbatim what the model returned, and a reader comparing a stored translation
    against a re-run should be able to see why they differ. ``markdown_stripped`` is
    only ever present when something really was removed — an absent key means the
    model's output is byte-for-byte what is stored.
    """
    out = strip_markdown_emphasis(text or "")
    if out != (text or ""):
        method = {**method, "markdown_stripped": True}
    return out, method


def _run_over_long_text(
    client,
    *,
    op: str,
    title: str,
    content: str,
    model: str,
    system: str,
    keep_alive,
    num_ctx: Any = _READ_NUM_CTX,
) -> tuple[str, dict]:
    """Run a USER-ASKED summarize/translate over text of any length.

    RULING 16: a user-driven operation NEVER silently truncates. Cutting a
    translation at 6,000 characters produces something indistinguishable from a
    complete translation of a shorter article -- the reader cannot tell, and that is
    exactly the kind of silence this project does not ship.

    Fits in one call -> one call, byte-identical to before. Too long -> the text is
    split at paragraph (then sentence) boundaries so that the parts CONCATENATE BACK
    to the whole, and:

      * translate  -- every part is translated and the results joined, because a
        translation of the whole is the concatenation of translations of its parts;
      * summary    -- every part is summarised, then those summaries are summarised
        together. A summary is NOT concatenative, so pasting part-summaries would
        produce a list, not a summary.

    Returns ``(text, method)``; ``method`` carries ``parts`` so the caller can label
    the result. The method change is disclosed, never hidden.
    """
    budget, script = _user_text_budget(content, num_ctx)
    head = f"Article title: {title or '(untitled)'}" if op == "summary" else f"Title: {title or '(untitled)'}"
    from src.ai_layer.context import chunk_text

    chunks = chunk_text(content or "", budget)
    if len(chunks) > 1:
        live_stats.bump("ai_in_parts")
    if len(chunks) <= 1:
        prompt = f"{head}\n\n{chunks[0] if chunks else ''}"
        result = client.generate(prompt, model=model, system=system, keep_alive=keep_alive)
        return _cleaned(result.text, {"parts": 1, "mode": "single", "script": script,
                                      "model": result.model})

    parts: list[str] = []
    used_model = model
    for i, chunk in enumerate(chunks, 1):
        prompt = f"{head} (part {i} of {len(chunks)})\n\n{chunk}"
        r = client.generate(prompt, model=model, system=system, keep_alive=keep_alive)
        parts.append(r.text or "")
        used_model = r.model or used_model
    if op == "translate":
        return _cleaned("\n\n".join(parts), {
            "parts": len(chunks),
            "mode": "chunked",
            "script": script,
            "model": used_model,
            "note": (
                f"Translated in {len(chunks)} parts, split at paragraph boundaries and "
                "joined. Every character of the article was translated."
            ),
        })
    combined = "\n\n".join(parts)
    r = client.generate(
        f"{head}\n\nThese are summaries of {len(chunks)} consecutive parts of one "
        f"article. Write ONE summary of the whole article from them.\n\n{combined}",
        model=model,
        system=system,
        keep_alive=keep_alive,
    )
    return _cleaned(r.text or combined, {
        "parts": len(chunks),
        "mode": "hierarchical",
        "script": script,
        "model": r.model or used_model,
        "note": (
            f"A hierarchical summary over {len(chunks)} parts: each part was summarised, "
            "then those summaries were summarised together. Every character of the "
            "article was read, but only through that two-step reduction."
        ),
    })


def _build_prompting(
    op: str,
    *,
    target: str | None = None,
    output_language: str | None = None,
    output_lang_code: str | None = None,
) -> tuple[str, str, str]:
    """Resolve ``(system_prompt, prompt_version, prompt_text)`` for an op.

    Prompts are operator-editable (Settings → Models). A non-empty stored override is
    used verbatim, else the built-in default; the version flags default-vs-custom, and
    ``prompt_text`` is the EXACT system text used (recorded per result so provenance
    stays honest even after the operator edits a prompt). Evaluated at call time, so
    the synthesis constants defined later in this module are available.

    ``output_language`` (the v2 language pin, maintainer 2026-06-17) fills the
    ``{language}`` placeholder of the summary/synthesis prompts. When unset, summary
    defaults to "the same language as the article" (faithful) and synthesis to
    "English" (a neutral default for multilingual inputs). ``target`` is the translate
    output language. A custom prompt may include ``{language}`` too — we substitute it
    either way, so operator prompts can pin the language as well.

    ``output_lang_code`` (maintainer 2026-06-21) is the UI language CODE; when given for
    summary/synthesis we append a native-language directive (``_NATIVE_DIRECTIVE``) so a
    weak model actually answers in the UI language instead of echoing the source.
    """
    from src.llm.prompts_i18n import prompt_for, prompt_version

    s = _llm_settings()
    overrides = {
        "summary": (s.llm_prompt_summary if s else ""),
        "translate": (s.llm_prompt_translate if s else ""),
        "synthesis": (s.llm_prompt_synthesis if s else ""),
    }
    override = (overrides.get(op) or "").strip()
    is_custom = bool(override)
    # RULING 14 (2026-07-31): the built-in body is now written in the UI language.
    # An OPERATOR OVERRIDE still wins verbatim -- unchanged contract: whoever wrote
    # their own prompt gets exactly it, in whatever language they wrote it, and no
    # translation table is consulted.
    template = override or prompt_for(op, output_lang_code)
    if op == "translate":
        tgt = (target or "English")
        system = _apply_target(template, tgt)
        base = "translate-custom" if is_custom else prompt_version(
            TRANSLATE_PROMPT_VERSION, output_lang_code)
        version = f"{base}:{tgt}"
    elif op == "synthesis":
        lang = (output_language or "").strip() or "English"
        system = template.replace("{language}", lang)
        version = ("synthesis-custom" if is_custom
                   else prompt_version(SYNTHESIS_PROMPT_VERSION, output_lang_code))
    else:  # summary
        lang = (output_language or "").strip() or "the same language as the article"
        system = template.replace("{language}", lang)
        version = ("summary-custom" if is_custom
                   else prompt_version(SUMMARY_PROMPT_VERSION, output_lang_code))
    if op in ("summary", "synthesis"):
        directive = _NATIVE_DIRECTIVE.get((output_lang_code or "").strip().lower())
        if directive:
            system = f"{system}\n\n{directive}"
    return system, version, system


class GenerateRequest(BaseModel):
    prompt: str
    model: str | None = None
    system: str | None = None


class SummarizeRequest(BaseModel):
    model: str | None = None
    # The language to WRITE the summary in (v2 language pin). The SPA passes the
    # current UI language; unset = "the same language as the article" (faithful).
    output_language: str | None = None
    # UI language CODE -> the native-language output directive (remark 13, 2026-06-24):
    # single-article summaries must come out in the UI language like bulk/synthesis do.
    ui_lang: str | None = None


class TranslateRequest(BaseModel):
    target_language: str = "English"
    model: str | None = None
    # UI language CODE. Ruling 14 (2026-07-31) put the built-in prompt BODY into
    # the operator's language, and this is the only thing that selects it. Unset
    # falls back to the English body -- the behaviour before the ruling, so an
    # older client keeps working exactly as it did.
    ui_lang: str | None = None


@router.get("/health")
def llm_health(client=Depends(get_llm_client)) -> dict:
    """Report whether the ACTIVE backend (Ollama or vLLM, B1) is reachable and
    which model(s) it has. Drives the top-bar "AI" pill (B4) -- green/red by
    ``available``, no model count."""
    from src.llm.backend import resolve_backend

    # ONE resolution pass -- this call already happened here, so the V4 capability
    # fields ride into the payload for free: the top-bar pill can then name the
    # REAL situation ("no backend at all") instead of a generic "offline" that
    # reads the same whether the fallback is up or down.
    try:
        resolved = resolve_backend()
    except Exception:  # noqa: BLE001 - a resolution hiccup must not break the health check
        resolved = {}
    # NEVER fabricate a backend name we did not resolve. This previously said
    # "ollama" unconditionally on failure -- a claim about which backend is active
    # that nothing had observed. None = honestly unknown.
    backend = resolved.get("backend")
    no_backend = resolved.get("no_backend")
    backend_reason = resolved.get("reason")
    # HARDWARE SUITABILITY (2026-07-30) -- a THIRD, distinct state for the pill.
    # "this machine cannot practically run a local LLM" is NOT the same as "the
    # backend is offline": the first is not fixed by starting anything, so the pill
    # must not invite the operator to start a backend that would then crawl. Built
    # ONCE and spread into BOTH branches below, so it can never be present in one
    # return and silently missing from the other. Reuses resolve_backend()'s own
    # `gpu` dict -> no additional nvidia-smi probe on this (event-driven) path.
    from src.llm.backend import inference_capability

    try:
        hw = inference_capability(gpu=resolved.get("gpu"))
        hw_fields = {
            "hardware_practical": hw["practical"],
            "hardware_reason": hw["reason"],
            "hardware_overridden": hw["overridden"],
        }
    except Exception:  # noqa: BLE001 - a probe hiccup must not break the health check
        # None = honestly unknown, NEVER a fabricated "practical" or "impractical".
        hw_fields = {
            "hardware_practical": None,
            "hardware_reason": None,
            "hardware_overridden": None,
        }
    try:
        installed = client.list_installed()
        return {
            "available": True,
            "backend": backend,
            "no_backend": no_backend,
            "backend_reason": backend_reason,
            "base_url": shown_address(client.base_url),  # row 236 (R734): sign-in details and query values masked
            "installed_models": installed,
            **hw_fields,
        }
    except LLMUnavailable as exc:
        return {
            "available": False,
            "backend": backend,
            "no_backend": no_backend,
            "backend_reason": backend_reason,
            "base_url": shown_address(client.base_url),  # row 236 (R734): sign-in details and query values masked
            "installed_models": [],
            "detail": http_detail(exc),
            **hw_fields,
        }


@router.get("/activity")
def llm_activity() -> dict:
    """Is a local model WORKING right now, and on what.

    "Serving" and "working" are different facts and the top-bar pill needs both:
    a backend that is up and idle, and a backend mid-inference, are the same green
    today. This is the second half.

    EVERY READ HERE IS IN-MEMORY -- the task registry is a dict behind a lock, the
    user-batch hold is a counter behind a lock, and the coordinator's status is its
    own job object. No DB query, no subprocess, no socket. That is the whole reason
    this can be polled at all: the 2026-07-01 field diagnostics (finding F5) traced
    an idle-app polling storm to ``/api/scheduler/activity`` hitting the ENCRYPTED
    store every 2s, ~28.9k times overnight. A poll is only cheap if what it reads is.

    THE EVIDENCE IS STRUCTURAL, not an enumeration. ``inflight()`` counts at the
    clients' ``generate()`` seam, which every local-model call must cross -- so a
    caller that did not exist when this was written is covered anyway. Enumerating
    "the things that run models" would have been wrong the first time somebody added
    a sweep without thinking of this file.

    The other two signals are for STEADINESS and WORDS, never for the verdict alone.
    A sweep between two calls has nothing in flight for an instant, and a pill that
    blinked off in those gaps would be strictly worse than one that did not move; a
    held batch or a running lane says the work is ongoing across them. They also name
    what it is doing, which a bare counter cannot.
    """
    from src.ai_layer.coordinator import user_batch_active
    from src.jobs.background import get_job
    from src.llm.inflight import inflight
    from src.monitoring.tasks import snapshot

    labels: list[str] = []
    # The keyed twin of each label, index for index (click-through B19, Q7): a label that
    # carries a value ("Summarizing “{title}”") names its frame, as the task-manager rows
    # do; a fixed sentence is its own key and needs none.
    frames: list[dict] = []
    sources: list[str] = []

    # 1. THE STRUCTURAL ONE: calls actually open at the client seam right now.
    calls = {"n": 0, "models": [], "backends": [], "oldest_elapsed_s": None}
    try:
        calls = inflight()
        if calls["n"]:
            sources.append("inflight")
    except Exception:  # noqa: BLE001 - a status probe must never break the pill
        pass

    # 2. Per-call work that also named itself (summarize/translate carry a title).
    try:
        for t in snapshot():
            if (t.get("kind") or "") == "llm":
                if "tasks" not in sources:
                    sources.append("tasks")
                labels.append(str(t.get("label") or "").strip())
                frames.append(
                    {"label_i18n": t["label_i18n"], "label_vars": dict(t.get("label_vars") or {})}
                    if t.get("label_i18n") else {}
                )
    except Exception:  # noqa: BLE001
        pass

    # 3. A user batch holding the model, or the coordinated background lane -- the
    #    two spans that persist across the gaps between individual calls.
    try:
        hold = user_batch_active()
        if hold.get("held"):
            sources.append("user_batch")
            for r in hold.get("holders") or []:
                labels.append(str(r))
                frames.append({})
    except Exception:  # noqa: BLE001
        pass
    try:
        job = get_job("ai-coordinator")
        st = job.status() if job else {}
        if st.get("state") == "running":
            sources.append("coordinator")
            labels.append(str(st.get("detail") or "background AI sweeps"))
            frames.append(
                {"label_i18n": st["detail_i18n"], "label_vars": dict(st.get("detail_vars") or {})}
                if st.get("detail") and st.get("detail_i18n") else {}
            )
    except Exception:  # noqa: BLE001
        pass

    # Paired by index, never zip: a frame that failed to build must cost its label nothing.
    kept = [(x, frames[i] if i < len(frames) else {}) for i, x in enumerate(labels) if x]
    labels = [x for x, _ in kept]
    first = kept[0][1] if kept else {}
    return {
        "working": bool(sources),
        # ONE label, because the caller is a hover title on a 46px pill. The count
        # rides beside it so one label is never read as the whole picture.
        "label": labels[0] if labels else None,
        "label_i18n": first.get("label_i18n"),
        "label_vars": first.get("label_vars"),
        "n_labels": len(labels),
        "calls_in_flight": calls["n"],
        "models": calls["models"],
        "oldest_call_elapsed_s": calls["oldest_elapsed_s"],
        "sources": sources,
        "method": (
            "Counted at the client generate() seam every local-model call crosses, "
            "plus the batch hold and the coordinated lane so the answer stays steady "
            "between calls. Elapsed is a measured age, never an estimate of what "
            "remains -- a model reports no such thing."
        ),
    }


@router.get("/backend")
def llm_backend_status() -> dict:
    """The full backend-resolution DECISION + the facts behind it (B1.3) --
    which backend is active, why, and the detection facts (GPU / vLLM installed
    + running / Ollama available). Drives the Settings -> AI tab's disclosure
    (the maintainer must never see a silent switch)."""
    from src.config.app_settings import load_settings
    from src.llm.backend import inference_capability, resolve_backend

    allow_impractical: bool | None = None
    try:
        s = load_settings()
        override = s.llm_backend if s.llm_backend != "auto" else None
        stored_override = s.llm_backend
        allow_impractical = bool(s.llm_allow_impractical_hw)
    except Exception:  # noqa: BLE001 - a settings hiccup must not break the status view
        override, stored_override = None, "auto"
    resolved = resolve_backend(override=override)
    resolved["stored_override"] = stored_override
    # HARDWARE SUITABILITY (2026-07-30, maintainer-ruled). A SEPARATE question from
    # "which backend would serve": this says whether running a local LLM on this
    # machine is practical at all. Reuses the `gpu` dict resolve_backend() just
    # produced, so this costs ZERO additional nvidia-smi probes, and passes the
    # already-loaded setting so it costs zero additional settings reads either.
    resolved["hardware"] = inference_capability(
        override=allow_impractical, gpu=resolved.get("gpu")
    )
    return resolved


@router.get("/models")
def llm_models(client: OllamaClient = Depends(get_ollama_client)) -> dict:
    """What the operator actually has installed in OLLAMA (live, local) + a
    suggested catalog -- the Ollama model-management panel (pull/remove),
    regardless of which backend is currently ACTIVE for inference (see
    ``/api/llm/backend`` for that).

    The picker should lead with `installed` (truth from Ollama). `catalog` is a
    hardware-annotated suggestion list with an honest `catalog_as_of` date --
    it goes stale fast; newer models may exist at https://ollama.com/library.
    """
    from src.llm.ollama import MINISTRAL_SUGGESTION, annotate_catalog, total_ram_gb

    try:
        installed = client.list_installed_detailed()
        available = True
    except LLMUnavailable:
        installed, available = [], False
    return {
        "available": available,
        "default": DEFAULT_MODEL,
        "active": active_model(),  # the stored UI choice (Q10), or the default
        "total_ram_gb": total_ram_gb(),
        "catalog_as_of": CATALOG_AS_OF,
        "catalog": annotate_catalog(),
        "installed": installed,
        # The one-click Ministral suggestion (maintainer 2026-07-29). Served BESIDE
        # `catalog`, never inside it: the catalog carries a "verified against
        # ollama.com/library" contract this tag has not met, and merging it in would
        # launder an unverified entry into a verified list. Its own `verification` and
        # `caveats` fields travel with it so the UI can state what is and is not known.
        "ministral": MINISTRAL_SUGGESTION,
    }


@router.get("/prompts")
def llm_prompts(lang: str | None = None) -> dict:
    """The local-LLM behaviour the operator can tune (maintainer 2026-06-17): the
    keep-alive duration and the editable SYSTEM PROMPTS, each with its built-in
    default and the current override ("" = using the default). Read by Settings → Models.

    Four system prompts — ``summary`` (used for one OR many articles), ``translate`` (one
    OR many; ``{target}`` is the target language), ``synthesis`` (one combined output
    across several), and ``ai_keywords`` (the built-in keyword/entity EXTRACTION prompt,
    Part B; ``{max_terms}`` is the per-article cap). Bulk reuses the single-article
    summary/translate prompt per article — there is no separate "several" prompt.

    ``lang``: the UI language code. Ruling 14 (2026-07-31) put the four built-in
    bodies into the operator's language, so the DEFAULTS shown here must follow --
    otherwise the editor would display an English placeholder while a French prompt
    was the one actually running, which is exactly the kind of quiet disagreement
    between what is shown and what is used that provenance exists to prevent. Unset
    = English, so an older client sees precisely what it saw before.
    """
    from src.ai_layer.extract import EXTRACT_PROMPT_VERSION
    from src.config.app_settings import AppSettings
    from src.llm.prompts_i18n import normalize_lang, prompt_for, prompt_version

    code = normalize_lang(lang)
    s = _llm_settings()
    return {
        "keep_alive": (s.llm_keep_alive if s else AppSettings().llm_keep_alive),
        "keep_alive_default": AppSettings().llm_keep_alive,
        "prompts": {
            "summary": {
                "default": prompt_for("summary", code),
                "current": (s.llm_prompt_summary if s else "") or "",
                "version": prompt_version(SUMMARY_PROMPT_VERSION, code),
            },
            "translate": {
                "default": prompt_for("translate", code),
                "current": (s.llm_prompt_translate if s else "") or "",
                "version": prompt_version(TRANSLATE_PROMPT_VERSION, code),
            },
            "synthesis": {
                "default": prompt_for("synthesis", code),
                "current": (s.llm_prompt_synthesis if s else "") or "",
                "version": prompt_version(SYNTHESIS_PROMPT_VERSION, code),
            },
            "ai_keywords": {
                "default": prompt_for("ai_keywords", code),
                "current": (s.llm_prompt_ai_keywords if s else "") or "",
                "version": prompt_version(EXTRACT_PROMPT_VERSION, code),
            },
        },
        "note": (
            "Empty = use the built-in default. The exact prompt used is recorded with "
            "each result (provenance). The translate prompt may contain {target} for the "
            "target language; the keyword-extraction prompt may contain {max_terms}. "
            "Save changes via Settings (PUT /api/settings)."
        ),
        # Which language's built-in bodies are shown above. Stated rather than
        # implied: an operator comparing this editor against a stored result's
        # prompt_version needs to know the two are talking about the same text.
        "prompt_language": code,
    }


@router.post("/generate")
def llm_generate(req: GenerateRequest, client: LlmBackend = Depends(get_llm_client)) -> dict:
    """Single-shot generation. 503 if Ollama/model unavailable."""
    model = req.model or active_model()
    try:
        result = client.generate(req.prompt, model=model, system=req.system)
    except LLMUnavailable as exc:
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=http_detail(exc)) from exc
    return {"model": result.model, "text": result.text}


# Ollama model tags: registry/name:tag with the usual punctuation. Validated so a
# user-supplied name can never inject into the Ollama request path.
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


class ModelRequest(BaseModel):
    model: str


@router.post("/pull")
def llm_pull(req: ModelRequest, client: OllamaClient = Depends(get_ollama_client)):
    """Pull (download + install) a model via the LOCAL Ollama process — STREAMS
    Ollama's real progress as NDJSON (invariant #20: never a fabricated bar).

    TRANSPORT HONESTY (maintainer Q9): the bytes egress via the Ollama process over
    CLEARNET, not the app's Tor proxy — the UI discloses this at consent. Airplane
    mode (kill switch) refuses the pull at the client. Gated by the ONE consent (#14)."""
    import json as _json

    if not _MODEL_RE.match(req.model or ""):
        raise HTTPException(status_code=400, detail="invalid model name")
    _refuse_protected_ai_install()  # R763: a status code, before the stream; the client refuses again inside it

    def _stream():
        try:
            for prog in client.pull(req.model):
                yield _json.dumps(prog, separators=(",", ":")) + "\n"
        except (LLMUnavailable, LLMError) as exc:
            yield _json.dumps({"error": http_detail(exc, limit=300)}, separators=(",", ":")) + "\n"

    return StreamingResponse(_stream(), media_type="application/x-ndjson")



def _refuse_protected_ai_install() -> None:
    """R763: a 409 naming why, before any AI-install job starts, while protected mode is on (or the settings cannot be read).

    Every AI-install download runs outside this process (the Ollama daemon, pip / uv, the Hugging Face snapshot), where the
    protected-mode proxy does not reach, so it would leave over a direct connection. The update helper refuses the same way.
    """
    from src.llm.install_transport import ai_install_refusal

    refusal = ai_install_refusal()  # R766: names the real reason, protected mode or settings that could not be read
    if refusal is not None:
        raise HTTPException(status_code=409, detail=refusal)


# Model-download QUEUE (§2.C1): pulls run one at a time, the rest queue, each
# cancellable. The streaming /pull above stays for the single-pull path; the queue
# is the multi-pull path surfaced in the task manager.
@router.post("/pull/queue")
def llm_pull_queue(req: ModelRequest) -> dict:
    """Add a model to the pull queue (one active pull at a time). The frontend gates
    this through the ONE network consent first (clearnet egress via Ollama, Q9)."""
    from src.llm.pull_queue import get_pull_manager

    _refuse_protected_ai_install()

    try:
        return get_pull_manager().enqueue(req.model)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    except RuntimeError as exc:
        # The pull worker could not start (R393): a conflict the caller can retry, never an unhandled 500.
        log_failure(_LOG, "model pull refused: the pull worker could not start", exc, level=logging.WARNING)
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.get("/pull/status")
def llm_pull_status() -> dict:
    """The active pull + queued models + recent history (for the AI tab + /api/jobs)."""
    from src.llm.pull_queue import get_pull_manager

    return get_pull_manager().status()


@router.post("/pull/cancel")
def llm_pull_cancel(req: ModelRequest) -> dict:
    """Cancel a queued model (removed) or the active pull (aborted — not resumable)."""
    from src.llm.pull_queue import get_pull_manager

    return get_pull_manager().cancel(req.model)


# --------------------------------------------------------------------------- #
#  Ollama BINARY installer (maintainer Q7=B, 2026-06-16): download + verify +
#  run the OFFICIAL installer, with consent + a VISIBLE elevation step. The
#  checksum is GitHub's OWN attestation (never fabricated); see src/llm/installer.
# --------------------------------------------------------------------------- #


@router.get("/install/status")
def llm_install_status() -> dict:
    """Is Ollama already installed, can the app install it here, and is elevation
    available without a password? Drives the AI tab's install panel."""
    from src.llm.installer import install_status

    return install_status()


@router.post("/install/prepare")
def llm_install_prepare() -> dict:
    """Download the OFFICIAL Ollama installer and VERIFY it against GitHub's
    attested SHA-256 before anything runs (never an unverified script). A network
    action over CLEARNET via the guarded factory — refused under airplane mode,
    gated by the ONE consent (#14). Returns the verified version + sha + the exact
    command to run it (and the app can run it when elevation is non-interactive).
    The release lookup is held to ``api.github.com`` and the download to GitHub's release hosts
    (``GITHUB_ASSET_HOSTS``): a redirect or an address off its list is refused, not followed, and
    answers 502 with a fixed sentence that names no host (``InstallerRedirectRefused``). Any other failure of either fetch
    answers 502 with its own fixed sentence and only ``HTTP <status>`` or the exception's class name (``InstallerFetchFailed``, R142)."""
    from src.llm.installer import (
        InstallerUnavailable,
        InstallerVerificationError,
        prepare_installer,
    )

    try:
        prepared = prepare_installer()
    except InstallerUnavailable as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
    except InstallerVerificationError as exc:
        raise HTTPException(status_code=502, detail=http_detail(exc)) from exc
    return prepared.to_dict()


class InstallRunRequest(BaseModel):
    path: str


@router.post("/install/run")
def llm_install_run(req: InstallRunRequest):
    """Run a previously prepared+verified installer, streaming its output as
    NDJSON (honest real progress, never a fabricated bar — invariant #20). Runs
    ONLY when elevation is available without a password (root / passwordless
    sudo); otherwise it streams an error telling the user the manual command —
    so the TTY-less backend can never hang on a password prompt. The script's own
    download of the binary egresses over CLEARNET (disclosed, Q9)."""
    import json as _json

    from src.llm.installer import InstallerError, InstallerStoppedLater, ollama_present, run_installer

    _refuse_protected_ai_install()  # R763: a status code, before the stream; run_installer refuses again inside it

    def _stream():
        try:
            for line in run_installer(req.path):
                if line.startswith("__exit__ "):
                    code = line.split(" ", 1)[1].strip()
                    # Ollama can be installed although a later, optional step of the script ended it with an error: say which it is.
                    yield _json.dumps(
                        {"event": "done", "exit_code": int(code or "1"), "ollama_present": ollama_present()},
                        separators=(",", ":"),
                    ) + "\n"
                else:
                    yield _json.dumps({"event": "line", "text": line[:500]}, separators=(",", ":")) + "\n"
        except InstallerError as exc:
            # ``installed`` is this run's own word, never a look at the disk: a second run refused beside an unfinished one is not an install.
            yield _json.dumps(
                {"event": "error", "error": http_detail(exc, limit=500), "installed": isinstance(exc, InstallerStoppedLater)},
                separators=(",", ":"),
            ) + "\n"

    return _ClosedOffTheLoop(_stream(), media_type="application/x-ndjson")


class _ClosedOffTheLoop(StreamingResponse):
    """A stream whose generator is closed on a thread of its own as soon as the response ends, however it ends.

    A plain generator is only closed when Python collects it after the page has gone, at no set time and on the server's own thread,
    where the installer's wait for its script would hold up every other request."""

    def __init__(self, gen: Generator[str], **kw: Any) -> None:
        super().__init__(gen, **kw)
        self._gen = gen

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            threading.Thread(target=self._gen.close, name="oo-ollama-install-close", daemon=True).start()


@router.post("/remove")
def llm_remove(req: ModelRequest, client: OllamaClient = Depends(get_ollama_client)) -> dict:
    """Remove an installed model via the LOCAL Ollama process."""
    if not _MODEL_RE.match(req.model or ""):
        raise HTTPException(status_code=400, detail="invalid model name")
    try:
        client.remove(req.model)
    except LLMUnavailable as exc:
        raise HTTPException(status_code=404, detail=http_detail(exc, limit=200)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=http_detail(exc, limit=200)) from exc
    return {"removed": req.model, "ok": True}


# --------------------------------------------------------------------------- #
#  vLLM lifecycle (B2, 2026-07-24 field-feedback Session B): detect / install /
#  start / stop, mirroring the Ollama binary-installer section above. vLLM is
#  GPU-first (RULED, out of scope for CPU mode) -- every mutating endpoint here
#  refuses honestly on a machine with no detected GPU, pointing at Ollama.
# --------------------------------------------------------------------------- #


@router.get("/vllm/status")
def vllm_status() -> dict:
    """Detect/installed/running facts for the Settings -> AI tab's vLLM panel
    (B2). Never a fabricated readiness -- a live health probe, not just the
    tracked-process flag."""
    from src.llm.vllm_lifecycle import status

    return status()


class VllmInstallRequest(BaseModel):
    version: str | None = None
    # The operator's explicit confirmation past a preflight WARNING (low RAM, or
    # a RAM-backed install target). Never overrides a BLOCKING refusal.
    acknowledge_low_resources: bool = False


_VLLM_INSTALL_JOB = None


def _get_vllm_install_job():
    """Lazily register the BackgroundJob (mirrors the keyword-triage/source-tags
    job registration pattern) -- avoids importing src.jobs.background at module
    load for a job that most installs never touch."""
    global _VLLM_INSTALL_JOB
    if _VLLM_INSTALL_JOB is None:
        from src.jobs.background import BackgroundJob, register_job

        def _worker(ctx, **kwargs):
            from src.llm.vllm_lifecycle import run_install_job

            return run_install_job(ctx, **kwargs)

        _VLLM_INSTALL_JOB = register_job(
            BackgroundJob("vllm-install", "Installing vLLM", _worker, cancellable=True)
        )
    return _VLLM_INSTALL_JOB


_VLLM_MODEL_JOB = None


def _get_vllm_model_job():
    """The model-WEIGHTS download job, separate from the vLLM install job.

    Two jobs, not one, because they fail and cancel for different reasons and an
    operator may legitimately want the second without repeating the first (a second
    model, or a first download after an install they already ran). Same lazy
    registration as its sibling above."""
    global _VLLM_MODEL_JOB
    if _VLLM_MODEL_JOB is None:
        from src.jobs.background import BackgroundJob, register_job

        def _worker(ctx, **kwargs):
            # ONE job serves both the single default-model download and a bench-roster
            # batch, so they can never run at once against the same cache and the task
            # manager shows one honest "downloading" entry rather than two.
            from src.llm.vllm_lifecycle import (
                run_model_download_job,
                run_models_download_job,
            )

            if "models" in kwargs:
                return run_models_download_job(ctx, **kwargs)
            return run_model_download_job(ctx, **kwargs)

        _VLLM_MODEL_JOB = register_job(
            BackgroundJob(
                "vllm-model-download", "Downloading the model", _worker, cancellable=True
            )
        )
    return _VLLM_MODEL_JOB


def pull_line(active: dict) -> dict:
    """One line for a running pull: English ``detail`` with the percentage, and the parts a page needs to write it in its own language
    (``detail_i18n`` / ``detail_vars``, plus ``percent``, absent while no bytes are being counted)."""
    phase, pct = active.get("status") or "pulling", active.get("percent")
    out: dict = {"detail": phase if pct is None else f"{pct}% · {phase}", "percent": pct}
    if active.get("detail_i18n"):
        out |= {"detail_i18n": active["detail_i18n"], "detail_vars": active.get("detail_vars") or {}}
    return out


def _pull_queue_state(artifact: str, queue: dict, installed: bool | None) -> dict:
    """The pull queue's view of ONE artifact, in the job vocabulary its vLLM sibling
    already speaks: ``state`` (running / done / error / cancelled / idle) + ``detail``.

    Why this exists at all (field report 2026-08-02): the caller that follows this
    endpoint waits for a ``state`` that is not ``"running"``, and NEITHER branch
    published one at the top level. The vLLM branch nested a BackgroundJob (which has
    a ``state``) under ``job``; the Ollama branch returned the raw queue, which has
    ``active``/``queue``/``history`` and no ``state`` anywhere. So the follower polled
    every three seconds forever and the setup chain hung on the download step on any
    machine -- the endpoint and its only consumer never agreed on where the answer
    lives. Both halves now answer in the follower's own vocabulary.

    ``idle`` is deliberately its own answer rather than being folded into ``done``:
    nothing was asked of the queue for this artifact, which is not the same as a
    finished download, and the two must not be told apart only by a comment. The
    already-installed case IS ``done``, because the goal state is reached -- with
    ``installed`` unknown (``None``, the daemon being down) it stays ``idle``, never
    a fabricated success."""
    active = queue.get("active") or {}
    if active.get("model") == artifact:
        return {"state": "running", **pull_line(active)}
    if artifact in (queue.get("queue") or []):
        return {"state": "running", "detail": "queued"}
    for entry in reversed(queue.get("history") or []):
        if entry.get("model") != artifact:
            continue
        status = entry.get("status") or ""
        if status == "done":
            return {"state": "done", "detail": "downloaded"}
        if status == "cancelled":
            # R765: a pull the switch to protected mode stopped says why, never a bare "cancelled" the operator did not click
            note = entry.get("note")
            return {"state": "cancelled", "detail": note or "cancelled", "stopped_note": note}
        # Anything else the queue recorded is a failure, and the queue's own error
        # text is the only honest detail -- never a generic "failed".
        return {"state": "error", "detail": entry.get("error") or status or "failed"}
    if installed:
        return {"state": "done", "detail": "already installed"}
    return {"state": "idle", "detail": "no download has been requested"}


def _job_view(job: dict) -> dict:
    """Lift a BackgroundJob's own ``state``/``detail`` to the top level, so the two
    branches of ``/default-model/status`` are followed the same way. A projection
    rather than a spread of the whole job: only the two fields the follower reads are
    promoted, so a future job field can never shadow ``plan`` or ``backend``."""
    return {"state": job.get("state"), "detail": job.get("detail") or job.get("error") or ""}


def _with_stop_note(job: dict) -> dict:
    """R765: a run that the switch to protected mode stopped says so, in ``stopped_note`` and in ``detail``, instead of a bare
    "cancelled" the operator never clicked."""
    from src.llm.install_transport import stop_note

    raw = job.get("result")
    result: dict = raw if isinstance(raw, dict) else {}
    # A run that finished as the switch landed reads "cancelled" too (``BackgroundJob`` labels any stopped run so); what it says it
    # installed or downloaded is used, so it gets no note saying otherwise.
    # (``is True``: the batch download counts its models under the same key, and a batch the switch cut short still gets its note.)
    finished = result.get("installed") is True or (result.get("downloaded") is True and not result.get("cancelled"))
    if job.get("state") == "cancelled" and not finished:
        note = stop_note(job.get("kind") or "", job.get("started_at"))
        if note:
            return {**job, "detail": note, "stopped_note": note}
    return job


@router.get("/default-model/status")
def default_model_status() -> dict:
    """Live state of the default-model download, for whichever backend serves.

    The Ollama half already had a live surface (the pull queue); the vLLM half had
    none, because there was no download to report on. There is now.

    BOTH halves now also report a top-level ``state``/``detail`` in the same
    vocabulary (2026-08-02): a caller that follows this endpoint to completion must
    not have to know which backend answered in order to recognise the end."""
    plan = _default_model_plan()
    if plan["backend"] != "vllm":
        from src.llm.pull_queue import get_pull_manager

        queue = get_pull_manager().status()
        view = _pull_queue_state(plan["artifact"], queue, plan.get("installed"))
        return {"backend": "ollama", "plan": plan, "queue": queue, **view}
    job = _with_stop_note(_get_vllm_model_job().status())
    return {"backend": "vllm", "plan": plan, "job": job, **_job_view(job), "stopped_note": job.get("stopped_note")}


@router.post("/vllm/install")
def vllm_install(req: VllmInstallRequest | None = None) -> dict:
    """Start the CONSENTED, task-manager-visible vLLM install (B2.3): a dedicated
    venv + ``pip install vllm==<verified version>`` (drags torch/CUDA, several
    GB -- disclosed via ``/api/llm/vllm/status``'s ``estimated_size_note``
    before the frontend even offers this button). Refuses (409) on a non-Linux
    host (no vLLM wheel exists there at all), a CPU-only machine, under
    airplane mode, or when the resource preflight BLOCKS (not enough disk to
    unpack the wheels) / WARNS without an acknowledgement (low RAM, or a
    RAM-backed install target); 409-free for an already-running install
    (returns its current status).

    The platform/CPU/airplane checks run HERE, synchronously, before the
    background job even starts -- ``run_install_job`` re-checks all three
    itself (defense in depth for any direct caller), but a check made only
    inside the worker THREAD would surface as an async job failure, not this
    endpoint's 409 (the BackgroundJob chassis returns immediately once
    ``.start()`` spawns the thread; an exception raised inside the worker
    never propagates back here). An already-in-flight install is reported
    409-free regardless of the current platform/GPU/airplane state (those
    conditions gate STARTING a new install, not an already-running one)."""
    from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted
    from src.llm.backend import detect_gpu
    from src.llm.vllm_lifecycle import (
        VLLM_VERIFIED_VERSION,
        install_preflight,
        platform_support,
    )

    body = req or VllmInstallRequest()
    job = _get_vllm_install_job()
    if job.status().get("running"):
        st = job.status()
        st["started"] = False
        return st
    _refuse_protected_ai_install()
    support = platform_support()
    if not support["supported"]:
        raise HTTPException(status_code=409, detail=support["reason"])
    if not egress_permitted(PURPOSE_AI_INSTALL):
        raise HTTPException(
            status_code=409,
            detail="Network is OFF (airplane mode): refusing to install vLLM. "
            "Turn airplane mode off, or allow the AI install to go online on its own.",
        )
    gpu = detect_gpu()
    if not gpu.get("available"):
        raise HTTPException(
            status_code=409,
            detail="No GPU detected on this machine -- vLLM is GPU-first and would "
            "install into a backend that can never usefully run. Use Ollama instead.",
        )
    # Same synchronous-duplication rationale as the three checks above: the worker
    # re-runs the preflight itself, but a check made only inside the worker THREAD
    # surfaces as an async job failure instead of this endpoint's 409. The detail is
    # a DICT here (not a string) so the frontend can tell an acknowledgeable warning
    # from a hard refusal and drive the confirm dialog from the real numbers.
    pre = install_preflight(version=body.version or VLLM_VERIFIED_VERSION, gpu=gpu)
    if pre["blocking"]:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "Cannot install vLLM on this machine.",
                "acknowledgeable": False,
                "blocking": pre["blocking"],
                "preflight": pre,
            },
        )
    if pre["requires_acknowledgement"] and not body.acknowledge_low_resources:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "This machine is below a resource floor for a vLLM install.",
                "acknowledgeable": True,
                "warnings": pre["warnings"],
                "preflight": pre,
            },
        )
    try:
        st = job.start(
            version=body.version or VLLM_VERIFIED_VERSION,
            acknowledge_low_resources=body.acknowledge_low_resources,
        )
        st["started"] = True
    except RuntimeError:
        # A run already in flight reads ``running`` and is the status the caller is meant to read; a worker thread that could not start
        # reads ``error`` (R393) and ``BackgroundJob.start`` has already logged it. The route keeps its contract: the status, ``started: false``.
        st = job.status()
        st["started"] = False
    return st


@router.get("/vllm/install/preflight")
def vllm_install_preflight() -> dict:
    """What a vLLM install would cost THIS machine, measured, before the click
    (V2): free disk on the volume the venv will live on, total system RAM, and
    whether that volume is RAM-backed. ``blocking`` = the install will be
    refused; ``warnings`` = refused unless ``acknowledge_low_resources`` is set;
    ``notes`` = a probe that could not read its value (stated, never estimated).
    Read-only, no network."""
    from src.llm.vllm_lifecycle import install_preflight

    return install_preflight()


@router.get("/vllm/install/status")
def vllm_install_status() -> dict:
    return _with_stop_note(_get_vllm_install_job().status())


@router.post("/vllm/install/cancel")
def vllm_install_cancel() -> dict:
    _get_vllm_install_job().cancel()
    return _get_vllm_install_job().status()


class VllmStartRequest(BaseModel):
    model: str
    max_model_len: int | None = None
    gpu_memory_utilization: float | None = None
    # Acknowledge a model whose estimated weights exceed this GPU's VRAM. The estimate
    # reads the model NAME, so a quantised repo that does not advertise it in its name
    # must remain startable by an operator who knows better -- the refusal is a guard
    # against a silent CUDA OOM, not a claim to know every model's true footprint.
    allow_oversized: bool = False


@router.post("/vllm/start")
def vllm_start(req: VllmStartRequest) -> dict:
    """Start the vLLM server bound to loopback (B2.2). Honest "starting…" state
    (model load takes tens of seconds -- never a fake instant green); poll
    ``/vllm/status`` for readiness. Refuses (409) when no GPU is detected or
    vLLM is not installed (RULED -- vLLM's CPU mode is never presented as
    viable; Ollama is the CPU path)."""
    if not _MODEL_RE.match(req.model or ""):
        raise HTTPException(status_code=400, detail="invalid model name")
    from src.llm.vllm_lifecycle import VllmLifecycleError, VllmUnsupportedError, start

    try:
        result = start(
            req.model,
            max_model_len=req.max_model_len,
            gpu_memory_utilization=req.gpu_memory_utilization,
            allow_oversized=req.allow_oversized,
        )
    except VllmUnsupportedError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
    except VllmLifecycleError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
    # A model just started under vLLM becomes the stored active choice for it,
    # so active_model()/the pill/the next generate() call agree with what is
    # actually being served (never a stale/mismatched setting).
    if result.get("started"):
        try:
            from src.config.app_settings import save_settings

            save_settings({"llm_model_vllm": req.model})
        except Exception as exc:  # noqa: BLE001 - a settings-persist hiccup must not fail the start
            _LOG.warning("the chosen model was not saved as a preference (%s)", type(exc).__name__)  # a restore's refusal included
    return result


@router.post("/vllm/stop")
def vllm_stop() -> dict:
    from src.llm.vllm_lifecycle import stop

    return stop()


def _provisioning_backend(r: dict) -> dict:
    """WHICH backend a DOWNLOAD should provision for -- which is not always the one
    :func:`resolve_backend` would route an inference call to right now.

    THE RULE ITSELF NOW LIVES IN ``src.llm.backend.provisioning_backend`` (2026-08-04),
    because a THIRD caller appeared: backend ACTIVATION ("which backend do I start")
    needs the same precedence, and a second copy of it is how two surfaces begin
    disagreeing about the same machine. This wrapper stays so the call sites and the
    tests that name it keep reading the same way; the body is one delegation.

    Field report 2026-08-02 ("the model does not download"), reproduced from the
    bundle: a laptop with an RTX 4070, vLLM installed but its server never started,
    and Ollama NOT installed at all. ``resolve_backend`` correctly answered
    ``"ollama"`` -- Ollama is the ruled fallback and its own reason said outright
    that NOTHING was reachable -- but reading that SELECTION as a download target
    named an Ollama tag and queued a pull into a daemon that does not exist. The
    setup panel meanwhile said "This machine will use vLLM", because the frontend
    picks its target from the hardware. Two notions of "which backend" met in one
    chain, and the honest one for provisioning is not the routing one:

      * ROUTING asks who can serve THIS request, so an unreachable backend is
        disqualified -- a stopped server would 503.
      * PROVISIONING asks what this machine will serve with ONCE SET UP, so
        "not running yet" is the normal state, and the answer must be what is
        installed (or, failing that, what the hardware can actually use).

    Precedence, and why: an explicit override wins (an operator's stated choice is
    never second-guessed, here as everywhere else) -> a REACHABLE backend wins next
    (something serves right now; feed that) -> otherwise installed-ness decides,
    with the GPU preference breaking a tie exactly as ``resolve_backend``'s auto
    branch does -> and when NEITHER is installed the hardware preference is
    reported together with ``prerequisite``, so the caller states what must be
    installed first instead of naming an artifact nothing here can fetch.

    Derived entirely from fields ``resolve_backend`` already returns: no extra
    probe, no second source of truth about what is installed."""
    from src.llm.backend import provisioning_backend

    return provisioning_backend(r)


def _default_model_plan() -> dict:
    """WHICH default-model artifact would be installed, for the backend that will
    actually serve, and by WHAT mechanism.

    The two backends do not merely want different files -- they DOWNLOAD differently,
    and pretending otherwise would be the fabrication here:

      * Ollama pulls a quantised image through the pull queue: a real download, one at
        a time, cancellable, with real byte progress.
      * vLLM fetches HuggingFace weights. It WOULD do that on its own at server start,
        which is why this used to report ``server_start`` and no download -- true, and
        useless as a button (field ask 2026-07-30: "there really should be a simple
        button to download locally Ministral-3b-instruct"). It now pre-fetches into the
        same HF cache the server reads, as a real job.

    Read-only and network-free: it reports the PLAN so the UI can label the button
    truthfully before the click, never after.
    """
    from src.llm.backend import resolve_backend
    from src.llm.ollama import MINISTRAL_SUGGESTION

    r = resolve_backend()
    pick = _provisioning_backend(r)
    backend = pick["backend"]
    mini = MINISTRAL_SUGGESTION
    if backend == "vllm":
        from src.llm.vllm_lifecycle import model_cache_state

        cache = model_cache_state(mini["vllm_model"])
        return {
            "backend": "vllm",
            "reason": r.get("reason"),
            "chosen_because": pick["chosen_because"],
            "prerequisite": pick["prerequisite"],
            "artifact": mini["vllm_model"],
            "mechanism": "download",
            "mechanism_note": (
                "Downloaded from Hugging Face into the local model cache the vLLM "
                "server reads at start. No percentage: the downloader reports progress "
                "as text, and turning that into a number here would be a guess."
            ),
            # A REAL answer now (the cache is probed) rather than the honest-but-useless
            # "we do not look", so the button can say "already downloaded" instead of
            # inviting a re-fetch of several GB the operator already holds. Still None,
            # never False, when the cache itself is unreadable.
            "installed": cache["cached"],
            "cache": cache,
            "size": "~8 GB (FP8 weights)",
            "license": mini["license"],
            "caveats": mini["caveats"],
        }
    installed = False
    try:
        client = OllamaClient()
        installed = any(m.get("tag") == mini["tag"] for m in client.list_installed_detailed())
    except LLMUnavailable:
        # The daemon is down, so "is it installed" is genuinely unknown -- NOT false.
        installed = None  # type: ignore[assignment]
    return {
        "backend": "ollama",
        "reason": r.get("reason"),
        "chosen_because": pick["chosen_because"],
        "prerequisite": pick["prerequisite"],
        "artifact": mini["tag"],
        "mechanism": "pull",
        "mechanism_note": (
            "Downloaded through the model pull queue — one at a time, cancellable, with "
            "real byte progress."
        ),
        "installed": installed,
        "size": mini["size"],
        "license": mini["license"],
        "caveats": mini["caveats"],
    }


@router.get("/default-model")
def default_model_plan() -> dict:
    """What "install the default model" would do on THIS machine (read-only)."""
    return _default_model_plan()


@router.post("/default-model/install")
def default_model_install() -> dict:
    """Install the default model for whichever backend will actually be used.

    Field ask 2026-07-30: "download the appropriate ministral from either vllm or
    ollama depending on which will be used". The choice is not re-derived here -- it
    comes from :func:`resolve_backend`, the same function the pill and every inference
    call already trust, so the button can never install for a backend that will not
    serve.

    BOTH paths egress CLEARNET (Ollama's registry / Hugging Face), and neither goes
    through Tor, so both are refused under the kill switch rather than only the one that
    happens to route through our own client.
    """
    from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted

    _refuse_protected_ai_install()
    if not egress_permitted(PURPOSE_AI_INSTALL):
        raise HTTPException(
            status_code=409,
            detail=(
                "Airplane mode is engaged. Downloading a model is clearnet traffic "
                "(the model registry / Hugging Face), so it is refused while offline. "
                "Local inference with an already-installed model still works. "
                "You can also allow the AI install to go online on its own, which "
                "does not start collecting."
            ),
        )
    plan = _default_model_plan()
    if plan["backend"] == "vllm":
        from src.llm.vllm_lifecycle import VllmUnsupportedError, venv_python

        # The downloader lives in the managed venv (huggingface_hub ships with vLLM),
        # so name THAT as the reason rather than failing generically -- the fix is one
        # button away, on the same panel.
        if not venv_python().is_file():
            raise HTTPException(
                status_code=409,
                detail=str(
                    VllmUnsupportedError(
                        "vLLM is not installed yet, and the model downloader lives in "
                        "its environment. Install vLLM first, then download the model."
                    )
                ),
            )
        job = _get_vllm_model_job()
        if job.status().get("running"):
            return {**plan, "action": "downloading", "result": job.status()}
        try:
            job.start(model=plan["artifact"])
        except RuntimeError as exc:
            # The worker thread could not start (``BackgroundJob.start`` has logged that, once), or a run began between the check above and
            # this call (R393). BEFORE the preference is saved: a model whose download did not begin is not the operator's chosen model.
            raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
        try:
            from src.config.app_settings import save_settings

            save_settings({"llm_model_vllm": plan["artifact"]})
        except Exception as exc:  # noqa: BLE001 - a settings hiccup must not read as a failed install
            _LOG.warning("the chosen model was not saved as a preference (%s)", type(exc).__name__)
        return {**plan, "action": "downloading", "result": job.status()}

    # The symmetric prerequisite check to the vLLM branch above (field report
    # 2026-08-02). The pull queue accepts any well-formed tag and only discovers the
    # daemon is missing inside its pump thread, so without this an operator with no
    # Ollama installed got a cheerful "queued" for a download that could never begin.
    # A queue that accepts work for an absent worker reports success it cannot deliver.
    if plan.get("prerequisite") == "ollama":
        raise HTTPException(
            status_code=409,
            detail=(
                "Ollama is not installed yet, and its pull queue is what downloads "
                "this model. Install Ollama first, then download the model."
            ),
        )

    from src.llm.pull_queue import get_pull_manager

    try:
        queued = get_pull_manager().enqueue(plan["artifact"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc
    except RuntimeError as exc:
        # The pull worker could not start (R393). Before ``save_settings`` below: a model whose download did not begin is not the
        # operator's chosen model.
        log_failure(_LOG, "default model install refused: the pull worker could not start", exc, level=logging.WARNING)
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
    try:
        from src.config.app_settings import save_settings

        save_settings({"llm_model": plan["artifact"]})
    except Exception as exc:  # noqa: BLE001 - the download is the load-bearing half
        _LOG.warning("the chosen model was not saved as a preference (%s)", type(exc).__name__)
    return {**plan, "action": "queued", "result": queued}


def _download_backend(explicit: str | None) -> dict:
    """The backend a model download is about, and why.

    An explicit choice from a panel wins: the vLLM section showing Hugging Face repos
    must not install Ollama tags because the machine happens to prefer Ollama today.

    ``provisioning_backend`` rides along on EVERY answer (2026-08-09) so a caller can
    tell "the backend this machine will serve with" from "the backend this particular
    panel asked about" without re-deriving it or parsing ``chosen_because``, which is a
    human sentence and not an API. The panel needs exactly that distinction to decide
    whether it is worth drawing at all -- see the field report on the bench roster."""
    from src.llm.backend import resolve_backend

    r = resolve_backend()
    pick = _provisioning_backend(r)
    if explicit in {"vllm", "ollama"} and explicit != pick["backend"]:
        installed = bool((r.get(explicit) or {}).get("installed"))
        return {
            "backend": explicit,
            "chosen_because": "explicitly requested by the panel",
            "prerequisite": None if installed else explicit,
            "provisioning_backend": pick["backend"],
        }
    return {**pick, "provisioning_backend": pick["backend"]}


def _queue_downloads(backend: str, ok: list[dict], refused: list[dict]) -> dict:
    """Route resolved artifacts to whichever downloader the backend uses.

    Extracted (2026-08-04) because the model-catalogue buttons and the bench roster
    ask the SAME question with different lists, and two copies of this routing would
    be two places for the egress posture and the refusal contract to drift. The bench
    comparison UI has since been removed (2026-08-12, one model app-wide); this routing
    was not, because it is what every model download goes through.

    ``refused`` is carried through untouched and added to, never replaced: an operator
    who selected four models and can have two is owed an account of four. One exception,
    stated: the vLLM path has ONE job for every model, so a job whose worker thread cannot
    start (R393) refuses the whole request with a 409 and the entries refused before it are
    not echoed; the caller asks again. A batch that queued nothing answers ``nothing_to_do``.
    """
    if not ok:
        return {"backend": backend, "action": "nothing_to_do", "queued": [], "refused": refused}

    if backend == "vllm":
        job = _get_vllm_model_job()
        if job.status().get("running"):
            return {
                "backend": backend,
                "action": "busy",
                "detail": "a model download is already running",
                "refused": refused,
                "result": job.status(),
            }
        try:
            job.start(models=[m["identifier"] for m in ok])
        except RuntimeError as exc:
            # One job downloads every model asked for, so a start that failed refuses all of them: 409 with the words, like the install
            # (``BackgroundJob.start`` has logged a failed thread start itself).
            raise HTTPException(status_code=409, detail=http_detail(exc)) from exc
        return {
            "backend": backend,
            "action": "downloading",
            "queued": [m["identifier"] for m in ok],
            "refused": refused,
            "result": job.status(),
        }

    from src.llm.pull_queue import get_pull_manager

    manager = get_pull_manager()
    queued: list[str] = []
    for m in ok:
        try:
            manager.enqueue(m["identifier"])
            queued.append(m["identifier"])
        except (ValueError, RuntimeError) as exc:
            # A malformed tag, or a pull worker that could not start (R393), is one model's problem, not the batch's: the failure is in the
            # pull history and the next model gets its own try.
            if isinstance(exc, RuntimeError):
                log_failure(_LOG, "model pull refused: the pull worker could not start", exc, level=logging.WARNING)
            refused.append({"key": m["key"], "label": m["label"], "reason": http_detail(exc)})
    if not queued:
        # Every model was refused (a malformed tag, or a pull worker that could not start): say so, like the empty batch above, so the
        # panel shows "it was refused" and not "Downloading:" beside an empty list.
        return {"backend": backend, "action": "nothing_to_do", "queued": [], "refused": refused}
    return {
        "backend": backend,
        "action": "queued",
        "queued": queued,
        "refused": refused,
        "result": manager.status(),
    }


@router.get("/models/install/status")
def model_install_status(backend: str | None = None) -> dict:
    """Live state of a model download, resolved by the SAME question as the install.

    Named for what it follows. It used to be ``/bench-roster/status`` because the bench
    roster was its first caller; the roster went with the 2026-08-12 one-model ruling and
    the download it reports on did not, so the old name would have been a route claiming
    to be about a thing that no longer exists.

    Not a reuse of ``/default-model/status``: that one resolves the backend from the
    default-model plan, so a panel installing on a machine that would otherwise
    provision the other backend would follow the wrong job and report a stranger's
    progress as its own. The follower must read the job the install actually started.

    HONEST SCOPE, because the two backends differ in kind. The vLLM path owns a single
    job, so its state IS this batch's state. The Ollama path enqueues into the shared
    pull queue, so what is reported is THE QUEUE -- which may carry pulls this batch did
    not ask for. ``queue_is_shared`` says which of the two you are reading rather than
    letting a caller assume."""
    pick = _download_backend(backend)
    if pick["backend"] == "vllm":
        job = _with_stop_note(_get_vllm_model_job().status())
        return {"backend": "vllm", "queue_is_shared": False, "job": job, **_job_view(job), "stopped_note": job.get("stopped_note")}

    from src.llm.pull_queue import get_pull_manager

    queue = get_pull_manager().status()
    active = queue.get("active")
    pending = queue.get("queue") or []
    line: dict = {}
    if active:
        line = pull_line(active)
        detail = f"{active.get('model', '')}: {line['detail']}"
    elif pending:
        detail = f"{len(pending)} waiting"
    else:
        detail = "nothing downloading"
    # R765: when the queue went quiet because the switch to protected mode stopped it, say so rather than "done".
    last = (queue.get("history") or [{}])[-1]
    stopped_note = last.get("note") if not (active or pending) and last.get("status") == "cancelled" else None
    return {
        "backend": "ollama",
        "queue_is_shared": True,
        "queue": queue,
        "state": "running" if (active or pending) else ("cancelled" if stopped_note else "done"),
        # The line's parts for a page in another language, with the model it is about: the queue may carry pulls this batch did not ask for.
        **line,
        "detail_model": active.get("model") if active else None,
        "detail": stopped_note or detail,
        "stopped_note": stopped_note,
    }


@router.get("/ollama/state")
def ollama_state() -> dict:
    """INSTALLED and RUNNING as two independent facts (field report 2026-07-29).

    Before this, the only Ollama predicate in any availability path was a probe of the
    RUNNING daemon, so an installed-but-stopped Ollama looked exactly like an absent
    one and the UI offered no control at all for it. Read-only, no network, and
    truthful while the daemon is down -- which is the whole point.
    """
    from src.llm.ollama_lifecycle import state

    return state()


@router.post("/ollama/start")
def ollama_start() -> dict:
    """Launch ``ollama serve`` (field report 2026-07-29: "a 'launch' button would then
    be made available to the user to start either service").

    Idempotent BY PROBE: an already-answering daemon reports ``started: false, reason:
    "already running"`` and nothing is spawned -- important because the daemon is
    frequently owned by systemd rather than by us. 409 when the binary is absent (that
    is an install problem, not a launch problem, and the install box is the right
    surface for it).

    NOT airplane-gated, deliberately: ``ollama serve`` binds a loopback port, and it is
    what makes the already-ruled offline loopback inference possible at all. Refusing it
    under the kill switch would make that allowance unusable exactly when it matters.
    Pull/remove stay refused offline -- their egress is real.
    """
    from src.llm.ollama_lifecycle import OllamaLifecycleError, start

    try:
        return start()
    except OllamaLifecycleError as exc:
        raise HTTPException(status_code=409, detail=http_detail(exc)) from exc


@router.post("/ollama/stop")
def ollama_stop() -> dict:
    """Stop an Ollama daemon THIS app started, and refuse any other by name.

    The refusal is the feature, not a limitation to route around: on most machines the
    daemon is systemd's or the operator's own terminal process, shared with everything
    else running there. The reply carries ``owned: false`` and names ``release_vram``
    as what does work, so a caller can free the GPU without stopping anything.

    Always 200: "not ours to stop" is an ANSWER, and an error status would push callers
    into treating a correct refusal as a fault.
    """
    from src.llm.ollama_lifecycle import owns_daemon, stop

    if not owns_daemon():
        return stop()  # the refusal by name: nothing to pause for a daemon this app will not stop
    return _after_runs_pause(stop, "stop")


@router.post("/ollama/release")
def ollama_release() -> dict:
    """Ask Ollama to drop the models it is holding, WITHOUT stopping it.

    This is the universal answer to "stop holding the GPU" — it works on a daemon this
    app does not own, costs at worst one model reload, and is how the card is handed to
    vLLM on a single-GPU machine. A queued summary or translation run in flight is paused first (below).
    """
    from src.llm.ollama_lifecycle import refusal, release_vram

    if refusal() is not None:
        return release_vram()  # row 234: the address is refused, so nothing is released and no run is paused for it
    return _after_runs_pause(release_vram, "release")


#: How often a deferred release or stop says, in the log, that it is still waiting for the run in flight (it stops within a
#: fraction of a second since R689, but a restore hold can keep it waiting). It never gives up: the run's stop is already committed, so it WILL pause, and the
#: operator was told the model is freed then.
_PAUSE_WAIT_S = 900.0
#: The deferred actions waiting for a pause, by name: a second click while the first waits adds nothing.
_DEFERRED: set[str] = set()
_DEFERRED_LOCK = threading.Lock()


def _after_runs_pause(action, what: str) -> dict:
    """Free the model without losing a run's work (R669): a queued summary or translation run in flight pauses first
    (R689: the generation in flight is dropped and redone on resume), and the release or stop happens once it has. With nothing running the action happens now. A run left
    paused waits for the operator's Resume, which skips every article it already stored."""
    from src.jobs.llm_bulk_queue import pause_for_backend, release_done, wait_paused

    deferred = {
        "deferred": True,
        "paused_runs": True,
        "reason": "the running summary or translation run pauses first; the model is freed then",
    }
    with _DEFERRED_LOCK:
        if what in _DEFERRED:
            return deferred
    # A run in flight pauses first; a model call a stop abandoned (R689) is waited for too, never freed under.
    paused = pause_for_backend()  # when True, the queue refuses a Resume until release_done() below
    if not paused and not abandoned_generations():
        return action()

    def _settled() -> None:
        if paused:
            release_done()

    def _later() -> None:
        try:
            while not wait_paused(_PAUSE_WAIT_S):
                _LOG.warning("ollama %s: still waiting for the run in flight to pause", what)
            wait_abandoned_generations(log_every_s=_PAUSE_WAIT_S, what=f"ollama {what}")
            try:
                action()
            except Exception as exc:  # noqa: BLE001 - a deferred release must never take the thread down unseen
                log_failure(_LOG, f"ollama {what} after the pause failed", exc, level=logging.WARNING)
        finally:
            with _DEFERRED_LOCK:
                _DEFERRED.discard(what)
            _settled()  # after the action: a Resume pressed meanwhile was refused, never run under the release

    with _DEFERRED_LOCK:
        if what in _DEFERRED:
            _settled()  # the other click's wait covers the run; this one's count is given back
            return deferred
        _DEFERRED.add(what)
    try:
        threading.Thread(target=_later, name=f"oo-ollama-{what}-after-pause", daemon=True).start()
    except RuntimeError as exc:  # no thread to wait in: the run is pausing, so wait here rather than free it under a generation
        with _DEFERRED_LOCK:
            _DEFERRED.discard(what)
        _settled()
        log_failure(_LOG, f"ollama {what}: could not wait in the background", exc, level=logging.WARNING)
        raise HTTPException(status_code=409, detail="The run is pausing; try again once it shows paused in the task manager.") from None
    return deferred


@router.get("/model-store")
def llm_model_store() -> dict:
    """Where local model weights live -- configured AND actually in use.

    Read-only, no network. The two differ exactly when a backend process was started
    by something other than this app (a systemd-managed Ollama is the common case),
    and saying so is the point: an operator whose models are still in ``~/.ollama``
    needs to know it is because that daemon is not ours, not because a setting failed.
    """
    from src.llm.model_store import store_report

    return store_report()


@router.post("/model-store/migrate")
def llm_model_store_migrate(reclaim: bool = False) -> dict:
    """Copy every other Ollama model store into the app folder.

    A COPY by default. Nothing in the app folder is overwritten: a blob already there
    is skipped, a manifest already there with other bytes leaves that model out (and
    the run not ok); the source is left untouched, and removing it is a SEPARATE,
    explicit step. Local filesystem only -- no network, so no egress gate applies.

    ``reclaim=True`` is that second step, and it is deliberately not the same button.
    It removes ONLY originals whose copy this call read again and found identical (a
    name alone proves nothing about the bytes), never a file that is the same file on
    both sides, and only after the whole copy succeeded, so an interrupted run leaves the source completely
    intact -- "move" on a multi-GB store interrupted halfway is how an operator loses
    both copies. It exists because a copy alone does not answer the ask: the folder the
    operator wanted emptied is still full afterwards, and doing the deletion silently as
    part of the copy would be a destructive default nobody chose.
    """
    from src.llm.model_store import migrate_ollama_store

    return migrate_ollama_store(delete_source=bool(reclaim))


@router.get("/models/catalog")
def llm_model_catalog(backend: str | None = None) -> dict:
    """Every model the AI tab offers, resolved for the backend that will serve, with
    live installed-state.

    ONE list, either backend: a model is an Ollama image or a Hugging Face repo
    depending on what is serving, and the operator presses one button either way. A
    model with no verified build for this backend is listed as unavailable WITH the
    reason -- hiding it would leave a shorter list and no explanation.

    ``installed`` is probed here rather than in the catalogue module, which stays pure:
    a probe belongs where it can fail without making the list unreadable. It is None,
    never False, when the probe itself could not answer -- an Ollama daemon that is
    down genuinely does not know what it has.
    """
    from src.llm.backend import resolve_backend
    from src.llm.model_catalog import catalog_for

    r = resolve_backend()
    pick = _provisioning_backend(r)
    chosen = (backend or "").strip().lower()
    if chosen not in {"ollama", "vllm"}:
        chosen = pick["backend"]
    out = catalog_for(chosen)
    out["chosen_because"] = pick["chosen_because"] if not backend else "explicitly requested"
    out["prerequisite"] = pick["prerequisite"]
    # WHICH ONE IS IN USE, so a picker built from this list can show the operator's own
    # choice rather than re-deriving it (2026-08-09). ``active_model()`` is the stored UI
    # setting falling back to the default -- the same answer /models publishes, read from
    # the same place, so the two surfaces cannot drift into disagreeing about it.
    out["active"] = active_model()

    have: set[str] | None = None
    if chosen == "ollama":
        try:
            # A model row with no "tag" contributes nothing: `have` is only ever used
            # for `m["artifact"] in have`, and None can never match an artifact id.
            have = {t for m in OllamaClient().list_installed_detailed() if (t := m.get("tag"))}
        except LLMUnavailable:
            have = None  # the daemon is down: unknown, NOT "none installed"
    for m in out["models"]:
        if not m["available"]:
            m["installed"] = False
            continue
        if chosen == "vllm":
            try:
                from src.llm.vllm_lifecycle import model_cache_state

                cache = model_cache_state(m["artifact"])
                m["installed"] = cache["cached"]
                # A partly-downloaded model is not installed, but it is also not
                # absent -- several GB are sitting on the disk. Say so, or the row
                # looks identical to one that was never fetched.
                if cache.get("incomplete"):
                    m["incomplete"] = cache["incomplete"]
                if cache.get("incomplete_files"):
                    m["incomplete_files"] = cache["incomplete_files"]  # row 612: which files, and why
                    m["incomplete_count"] = cache.get("incomplete_count", len(cache["incomplete_files"]))
                    # Row 618: under a pin on another revision, "download it again" cannot work; the page says so.
                    m["pin_blocks_completion"] = bool(cache.get("pin_blocks_completion"))
            except Exception:  # noqa: BLE001 - an unreadable cache is unknown, not absent
                m["installed"] = None
        else:
            m["installed"] = None if have is None else (m["artifact"] in have)
    return out


class ModelInstallRequest(BaseModel):
    """Which catalogue models to download. ``keys`` are catalogue keys, never raw
    identifiers: a caller cannot smuggle an arbitrary repo or tag through this
    endpoint, and every string that reaches a download came from a dated catalogue.
    Same discipline as the catalogue resolution above."""

    keys: list[str] = []
    backend: str | None = None


@router.post("/models/install")
def llm_model_install(req: ModelInstallRequest | None = None) -> dict:
    """Download the selected catalogue models for the backend that will serve.

    The same egress posture as every other model download: this is CLEARNET traffic
    (Hugging Face / the Ollama registry) through a process outside this app's Tor
    routing, so it is refused under the kill switch and the operator can allow the AI
    install online on its own.
    """
    from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted
    from src.llm.model_catalog import identifiers_for

    _refuse_protected_ai_install()
    if not egress_permitted(PURPOSE_AI_INSTALL):
        raise HTTPException(
            status_code=409,
            detail=(
                "Airplane mode is engaged. Downloading models is clearnet traffic "
                "(Hugging Face / the model registry), so it is refused while offline. "
                "You can allow the AI install to go online on its own, which does not "
                "start collecting."
            ),
        )
    body = req or ModelInstallRequest()
    pick = _download_backend(body.backend)
    backend = pick["backend"]
    if pick["prerequisite"]:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{'vLLM' if backend == 'vllm' else 'Ollama'} is not installed yet, and "
                "it is what downloads these models. Set up the local AI first."
            ),
        )
    ok, refused = identifiers_for(backend, body.keys)
    return _queue_downloads(backend, ok, refused)


class CustomModelRequest(BaseModel):
    """A model the OPERATOR named, rather than one this app ships."""

    identifier: str = Field(
        default="",
        # Both examples read from the dated source, for the same reason the refusals
        # below do: this description is what a caller reads in the schema, and a
        # re-typed identifier drifts from the registry entry that governs it.
        description=(
            f"an Ollama tag ({MINISTRAL_SUGGESTION['tag']}) or a Hugging Face repo id "
            f"({MINISTRAL_HF['repo']}) — which one depends on the backend"
        ),
    )
    backend: str | None = None


#: What each backend's identifier looks like, for the ONE case a wrong shape can be
#: PROVEN rather than guessed. A Hugging Face repo id never contains a colon; an Ollama
#: tag routinely does, and ``:latest`` is implied when it does not. So an identifier with
#: a colon handed to vLLM is an Ollama tag in the wrong box, and saying so beats a
#: download that 404s ten seconds later.
#:
#: The mirror case is NOT symmetrical and is deliberately not refused: ``library/mistral``
#: is a perfectly good colon-less Ollama tag and ``owner/name`` is a perfectly good repo
#: id, so a slash proves nothing in that direction. That one goes through and the
#: backend's own error is reported — refuse what you can prove wrong, report what you
#: cannot.
_HF_REPO_RE = re.compile(r"^[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*$")


def _custom_identifier_refusal(backend: str, identifier: str) -> str | None:
    """Why ``identifier`` cannot be what ``backend`` was asked for, or None.

    The example in each refusal is READ from the dated source rather than typed here.
    A refusal's whole job is to show the shape that would have worked, so an example
    that has drifted from the registry teaches the wrong string at the one moment the
    operator is copying it.
    """
    from src.llm.ollama import MINISTRAL_HF

    example = MINISTRAL_HF["repo"]
    if ".." in identifier:
        # Never a real tag or repo id, and it is the one shape that would matter if any
        # of this ever reached a path.
        return "'..' is never part of a model name."
    if backend != "vllm":
        from src.llm.remote_models import REFUSAL, is_cloud_name

        # R671: a cloud model is a stub that forwards every prompt to Ollama's cloud; it is never downloaded here.
        return REFUSAL if is_cloud_name(identifier) else None
    if ":" in identifier:
        return (
            f"'{identifier}' looks like an Ollama tag, and vLLM downloads Hugging Face "
            f"repositories. Use the owner/name form, for example {example}."
        )
    if not _HF_REPO_RE.match(identifier):
        return (
            f"'{identifier}' is not a Hugging Face repo id. They are owner/name, for "
            f"example {example}."
        )
    return None


@router.post("/models/pull-custom")
def llm_pull_custom_model(req: CustomModelRequest) -> dict:
    """Download a model the operator named, in whichever form their backend uses.

    RULED 2026-08-12 (maintainer): one model app-wide, *"keep in the UI the option for
    users to use their own models"*. This is that option, and the reason it is an
    endpoint rather than a straight call to the Ollama pull queue is that the two
    backends take different artifacts: an Ollama image and a Hugging Face repo. A field
    that only ever queued Ollama tags would be dead on a GPU machine, which is the
    machine class most likely to want a different model.

    Same egress posture and the same refusal contract as the catalogue download beside
    it — this is CLEARNET traffic through a process outside this app's Tor routing, so
    it is refused under the kill switch, and a refusal travels back with its reason
    rather than as a silent no-op.

    NOTHING HERE IS VERIFIED, and the caller is told so. The catalogue's identifiers sit
    under a dated registry entry precisely so a stale one is caught by a freshness test;
    an operator's own string has no such backing, so what this can honestly do is check
    the SHAPE and let the backend answer for the rest.
    """
    from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted

    identifier = (req.identifier or "").strip()
    if not identifier:
        raise HTTPException(status_code=400, detail="No model name was given.")
    from src.llm.remote_models import REFUSAL, is_cloud_name

    if is_cloud_name(identifier):
        # R671, answered before the airplane check: going online would not make a cloud model acceptable, so it is never the advice.
        return {
            "backend": "ollama",
            "action": "nothing_to_do",
            "queued": [],
            "refused": [{"key": identifier, "label": identifier, "reason": REFUSAL}],
        }
    _refuse_protected_ai_install()
    if not egress_permitted(PURPOSE_AI_INSTALL):
        raise HTTPException(
            status_code=409,
            detail=(
                "Airplane mode is engaged. Downloading models is clearnet traffic "
                "(Hugging Face / the model registry), so it is refused while offline. "
                "You can allow the AI install to go online on its own, which does not "
                "start collecting."
            ),
        )
    pick = _download_backend(req.backend)
    backend = pick["backend"]
    if pick["prerequisite"]:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{'vLLM' if backend == 'vllm' else 'Ollama'} is not installed yet, and "
                "it is what downloads models. Set up the local AI first."
            ),
        )
    refusal = _custom_identifier_refusal(backend, identifier)
    if refusal:
        return {
            "backend": backend,
            "action": "nothing_to_do",
            "queued": [],
            "refused": [{"key": identifier, "label": identifier, "reason": refusal}],
        }
    return _queue_downloads(
        backend,
        [{"key": identifier, "label": identifier, "identifier": identifier}],
        [],
    )


@router.get("/uninstall/plan")
def llm_uninstall_plan() -> dict:
    """What removing the local AI would do on THIS machine (read-only, removes nothing).

    Its own endpoint rather than a field on the action, because the answer IS the
    consent: how many bytes each backend would free, and — the part that matters — which
    pieces this app cannot remove at all. An operator who presses "uninstall" and is
    told afterwards that the program is still there has been surprised by something they
    could have been shown first.
    """
    from src.llm.uninstall import uninstall_plan

    return uninstall_plan()


class UninstallRequest(BaseModel):
    """Which backends to remove, and whether the models go with them."""

    backends: list[str] = Field(
        default_factory=list,
        description=(
            "'vllm' and/or 'ollama'. Explicit rather than derived: 'the current backend' "
            "has three different answers in this app (routing, provisioning, activation) "
            "and a destructive action must act on the one the operator was shown."
        ),
    )
    delete_models: bool = Field(
        default=False,
        description=(
            "also delete the downloaded weights in this app's own model folders. A store "
            "you pointed elsewhere is reported, never deleted."
        ),
    )
    confirm: bool = Field(default=False, description="must be true; there is no undo")


@router.post("/uninstall")
def llm_uninstall(req: UninstallRequest) -> dict:
    """Remove the named backends, and optionally the models.

    Removes only what this app installed — its own vLLM environment and the model
    folders inside its own data directory. The Ollama program was installed on the
    system with administrator rights and is reported with the commands to remove it
    rather than deleted, the same line :func:`ollama_lifecycle.stop` draws for a daemon
    this app did not spawn.

    LOCAL AND OFFLINE: this deletes files, so there is no egress gate — nothing here
    reaches the network, and refusing it under airplane mode would block the one
    operation an offline operator has every reason to run.

    The reply reports what was removed AND what was kept with each reason, and
    ``complete`` is computed from that rather than asserted.
    """
    if not req.confirm:
        raise HTTPException(
            status_code=400,
            detail="Uninstalling is not undoable, so it needs an explicit confirmation.",
        )
    if not req.backends:
        raise HTTPException(status_code=400, detail="No backend was named.")
    from src.llm.uninstall import uninstall

    return uninstall(backends=list(req.backends), delete_models=bool(req.delete_models))


@router.get("/activation")
def llm_activation_plan() -> dict:
    """Which backend would be STARTED on this machine, and whether it can be.

    Read-only. The third "which backend" question, distinct from routing
    (``/backend``) and from provisioning (``/default-model``) -- see
    ``src.llm.activation``.
    """
    from src.llm.activation import activation_plan

    return activation_plan()


@router.post("/activation/start")
def llm_activation_start() -> dict:
    """Bring a local backend up: vLLM where it can run, Ollama otherwise, and
    whichever one the operator explicitly chose regardless.

    This is what the AI control does when the operator switches local AI on. Before
    it existed, "Start background AI" probed a backend that nothing had started,
    found nothing, and spent its whole retry budget on a condition retrying cannot
    change ("local model hiccup", ten times).

    ALWAYS 200: an ordinary refusal (nothing installed, weights not downloaded) is a
    sentence in the payload, not an exception -- the caller is a button, and a stack
    trace is not an answer to "please start". ``ready`` is the only field that claims
    the backend is answering; a vLLM start reports ``started: true, ready: false``
    while the engine loads, which is the truth and not a failure.

    Not airplane-gated, for the reason the Ollama launch endpoint above already
    states: both servers bind loopback and this is what makes ruled offline inference
    possible. The one start that WOULD egress -- vLLM fetching uncached weights from
    Hugging Face inside its own subprocess -- is refused by name in the plan instead.
    """
    from src.llm.activation import ensure_running

    return ensure_running()


@router.post("/articles/{article_id}/summarize")
def summarize_article(
    article_id: int,
    req: SummarizeRequest,
    db: Session = Depends(get_db),
    client: LlmBackend = Depends(get_llm_client),
) -> dict:
    """Summarize a stored article with a local model and persist it with provenance."""
    article = db.query(Article).filter_by(id=article_id).filter(not_a_stand_in_article()).first()
    if article is None:
        raise HTTPException(status_code=404, detail=f"Article {article_id} not found.")
    if not article.content:
        raise HTTPException(status_code=400, detail="Article has no content to summarize.")

    model = req.model or active_model()
    system, prompt_version, prompt_text = _build_prompting(
        "summary", output_language=req.output_language, output_lang_code=req.ui_lang
    )
    # Visible in the task manager while the model runs ("is an LLM working?").
    from src.monitoring.tasks import track

    _t = (article.title or "article")[:48]
    try:
        with track("llm", f"Summarizing “{_t}”", detail=f"model {_label_model(model)}",
                   label_i18n="Summarizing “{title}”", label_vars={"title": _t},
                   detail_i18n="model {model}", detail_vars={"model": _label_model(model)}):
            text, method = _run_over_long_text(
                client, op="summary", title=article.title or "", content=article.content,
                model=model, system=system, keep_alive=_effective_keep_alive(),
            )
    except LLMUnavailable as exc:
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=http_detail(exc)) from exc

    # The METHOD is provenance: a hierarchical summary over 4 parts is a different
    # artifact from a single-call one, and the stored row has to be able to say which.
    stored_version = _version_with_method(prompt_version, method)
    analysis = ArticleAnalysis(
        article_id=article.id,
        kind="summary",
        result=text,
        model=method.get("model") or model,
        prompt_version=stored_version,
        prompt_text=prompt_text,
        created_at=datetime.now(UTC),
    )
    db.add(analysis)
    db.commit()
    live_ai.article_done("summary")
    return {
        "analysis_id": analysis.id,
        "article_id": article.id,
        "kind": "summary",
        "model": analysis.model,
        "prompt_version": stored_version,
        "result": text,
        "method": method,
        "created_at": analysis.created_at.isoformat() if analysis.created_at else None,
    }


@router.post("/articles/{article_id}/translate")
def translate_article(
    article_id: int,
    req: TranslateRequest,
    db: Session = Depends(get_db),
    client: LlmBackend = Depends(get_llm_client),
) -> dict:
    """Translate a stored article into a target language with a local model.

    A faithful translation (not a summary) is persisted with provenance so foreign
    sources become part of the searchable corpus -- widening world awareness without
    any text leaving the machine.
    """
    article = db.query(Article).filter_by(id=article_id).filter(not_a_stand_in_article()).first()
    if article is None:
        raise HTTPException(status_code=404, detail=f"Article {article_id} not found.")
    if not article.content:
        raise HTTPException(status_code=400, detail="Article has no content to translate.")

    model = req.model or active_model()
    system, prompt_version, prompt_text = _build_prompting(
        "translate", target=req.target_language, output_lang_code=req.ui_lang
    )
    from src.monitoring.tasks import track

    _t = (article.title or "article")[:48]
    try:
        with track("llm", f"Translating → {_label_target(req.target_language)}: “{_t}”", detail=f"model {_label_model(model)}",
                   detail_i18n="model {model}", detail_vars={"model": _label_model(model)},
                   **_translate_label_frame(req.target_language, "Translating → {language}: “{title}”",
                                            title=_t)):
            text, method = _run_over_long_text(
                client, op="translate", title=article.title or "", content=article.content,
                model=model, system=system, keep_alive=_effective_keep_alive(),
            )
    except LLMUnavailable as exc:
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=http_detail(exc)) from exc

    stored_version = _version_with_method(prompt_version, method)
    analysis = ArticleAnalysis(
        article_id=article.id,
        kind="translation",
        result=text,
        model=method.get("model") or model,
        prompt_version=stored_version,
        prompt_text=prompt_text,
        created_at=datetime.now(UTC),
    )
    db.add(analysis)
    db.commit()
    live_ai.article_done("translation")
    return {
        "analysis_id": analysis.id,
        "article_id": article.id,
        "kind": "translation",
        "source_language": article.language,
        "target_language": req.target_language,
        "model": analysis.model,
        "prompt_version": analysis.prompt_version,
        "result": text,
        "method": method,
        "created_at": analysis.created_at.isoformat() if analysis.created_at else None,
    }


def _parse_target_language(prompt_version: str | None) -> str | None:
    """The translation target language is stored INSIDE the prompt version as
    ``translate-v2:French`` (or ``translate-custom:French``, and ``translate-v1:…`` on
    older rows) — provenance with no extra column. Recover it for display, covering the
    default, custom, and legacy prompt cases (any ``translate-*:lang``).

    E-S4 (2026-08-01): a chunked run appends ``+chunked-3`` to the SAME string, so the
    method suffix is stripped here. This field is value-bearing — a parser that read
    the suffix as part of the language would print "French+chunked-3" as the target,
    which is why ``_version_with_method`` refuses to append when it cannot do so
    without also risking the 50-character truncation cutting into the language."""
    if prompt_version and prompt_version.startswith("translate-") and ":" in prompt_version:
        return prompt_version.split(":", 1)[1].split("+", 1)[0] or None
    return None


@router.get("/articles/{article_id}/analyses")
def list_article_analyses(
    article_id: int,
    kind: str | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """List the stored LLM analyses (summaries / translations / …) for an article.

    Newest first. EVERY past result is kept — a new summary/translation never
    replaces an old one (maintainer-ruled), so the reader shows the latest and folds
    the rest. Each row carries its full provenance (model, prompt version, date) so
    no generated text is ever shown without its origin.

    Read-only by construction: these rows live in ``article_analyses``, NOT in
    ``articles``, and the keyword indexer only ever reads ``articles.content`` — so a
    summary or translation is NEVER keyword-indexed or fed into the analytics (the
    maintainer-agreed contract). This endpoint only reads them back.
    """
    article = db.query(Article).filter_by(id=article_id).filter(not_a_stand_in_article()).first()
    if article is None:
        raise HTTPException(status_code=404, detail=f"Article {article_id} not found.")
    qy = db.query(ArticleAnalysis).filter(ArticleAnalysis.article_id == article_id)
    if kind:
        qy = qy.filter(ArticleAnalysis.kind == kind)
    rows = qy.order_by(ArticleAnalysis.created_at.desc(), ArticleAnalysis.id.desc()).all()
    return {
        "article_id": article_id,
        "source_language": article.language,
        "count": len(rows),
        "analyses": [
            {
                "id": r.id,
                "kind": r.kind,
                "result": r.result,
                "model": r.model,
                "prompt_version": r.prompt_version,
                "prompt_text": r.prompt_text,
                "target_language": _parse_target_language(r.prompt_version),
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


# --------------------------------------------------------------------------- #
#  Corpus-wide synthesis (0.0.8 part 2, WP4 / RM-12)
# --------------------------------------------------------------------------- #

SYNTHESIS_PROMPT_VERSION = "synthesis-v2"
_SYNTHESIS_SYSTEM = _PROMPTS["synthesis"]["en"]
def _leaving_now(s: Session, ids: list[int]) -> set[int]:
    """Row 575 (R856 (4)): which of ``ids`` are, at this moment, articles of a source whose delete has started and not finished.
    The session's open read (if any) is ended first, so a delete committed since is seen."""
    if not ids:
        return set()
    s.commit()  # nothing is pending between batches (each result commits): this only ends the read snapshot
    return {int(i) for (i,) in s.query(Article.id).filter(Article.id.in_(ids), Article.id.in_(deleting_ids_select()))}


def _count_deleting(db: Session, ids) -> int:
    """Row 542 (R856 (4)): how many of ``ids`` are articles of a source whose delete has started and not finished (the
    explicit-id paths leave them out; the query path's search gate never returns them). A count only, never a name."""
    from sqlalchemy import func

    ids = [i for i in ids if isinstance(i, int)]
    if not ids:
        return 0
    return int(db.query(func.count(Article.id)).filter(Article.id.in_(ids), Article.id.in_(deleting_ids_select())).scalar() or 0)


def _explicit_articles(db: Session, ids: list[int]) -> tuple[list, int, int, int, set[int]]:
    """Row 720 (row 409): the chosen articles of an explicit set, each read in its own corpus file.

    Returns ``(rows, left out as being deleted, left out as unread, segment files not read, ids read from a segment)``.
    With no segment this is the shared-file read as before. With the set open, each id is placed first
    (``corpus_files.locate``): an id a segment holds is that segment's article, read there (``segment_search.load_rows``, a
    read-only row), and the shared file's row at the same number is another article, never read for it. An id whose segment
    cannot be read is in no row and is counted. While the set is closed with files, an id inside a registered segment's
    range cannot be placed: it is counted as unread too, never answered from the shared file."""
    from src.analytics import corpus_files as _cf
    from src.database import segment_search as _ss

    def shared(part: list[int]) -> tuple[list, int]:
        if not part:
            return [], 0
        # A selection made before a delete started (a Home card's ids, the members picked in the analysis window) still
        # names the leaving source's articles: they never reach the model, as the query path's search gate already ensures.
        rows = (db.query(Article).filter(Article.id.in_(part)).filter(not_a_stand_in_article())
                .filter(Article.id.not_in(deleting_ids_select())).all())
        return rows, _count_deleting(db, part)

    segs = _ss.active()
    if segs is None:
        if not _cf.segments_closed_with_files():
            return (*shared(ids), 0, 0, set())
        from src.database.segment_delete import segments_to_reach

        ranges = [(s.id_lo, s.id_hi) for s in segments_to_reach(db)]  # the registry is in the shared file: read while closed
        unplaced = {int(i) for i in ids if any(lo <= i and (hi is None or i <= hi) for lo, hi in ranges)}
        rows, leaving_n = shared([i for i in ids if i not in unplaced])
        return rows, leaving_n, len(unplaced), 1 if unplaced else 0, set()  # how many files is not known while closed

    from src.analytics.quarantine_scope import deleting_sources_select
    from src.database.maintenance import other_connection_watch

    uniq = list(dict.fromkeys(int(i) for i in ids))
    files = _cf.locate(segs, uniq, watch=other_connection_watch(db), stand_ins=True)
    rows, leaving_n = shared([i for i in uniq if i not in files.where])
    wanted = [i for i in files.readable(uniq) if i in files.where and i not in files.stand_ins]
    by_seg = {s: v for s, v in files.groups(wanted).items() if s is not None}
    seg_rows, not_read = _ss.load_rows(db, segs, by_seg) if by_seg else ({}, [])
    missed = set(files.missed) | set(not_read)
    unread = sum(1 for i in uniq if i not in files.stand_ins and files.where.get(i) in missed)
    kept = list(seg_rows.values())
    if kept:
        # R856 (4) in a segment: the sources whose delete is open are named in the shared file (``search_everywhere``'s rule)
        leaving = {int(s) for (s,) in db.execute(deleting_sources_select()) if s is not None}
        kept = [r for i, r in seg_rows.items() if getattr(r, "source_id", None) not in leaving]  # columns set at run time
        leaving_n += len(seg_rows) - len(kept)
    return rows + kept, leaving_n, unread, len(missed), {i for i, r in seg_rows.items() if r in kept}


_SYNTHESIS_MAX_ARTICLES = 20
# Total prompt budget across all excerpts (keeps a small CPU model's context safe).
_SYNTHESIS_BUDGET_CHARS = 24_000
# Chunk size for id IN(...) queries in bulk_llm (audit finding 2026-07-17): the
# 2026-06-20 ruling deliberately removed bulk_llm's old article-count cap so it can
# process the WHOLE matched set uncapped -- which also removed the incidental
# protection that cap gave against SQLite's historical ~999 bound-variable
# ceiling. A card/search selection can legitimately carry thousands of ids (a
# Home card's article_ids can run to 2000; a broad search's matched set can run
# to tens of thousands), so both id IN(...) queries below must chunk. Matches the
# repo-wide _IN_CHUNK/GRAPH_ARTICLE_CAP/_FTS_ID_CHUNK convention.
_BULK_ID_CHUNK = 900


class SynthesizeRequest(BaseModel):
    article_ids: list[int] | None = None
    query: str | None = None
    model: str | None = None
    output_language: str | None = None  # v2 language pin (default English for synthesis)
    ui_lang: str | None = None  # UI language CODE -> native output directive (2026-06-21)


@router.post("/synthesize")
def synthesize_articles(
    req: SynthesizeRequest,
    db: Session = Depends(get_db),
    client: LlmBackend = Depends(get_llm_client),
) -> dict:
    """Synthesize a bounded SET of stored articles with a local model.

    Bounded fan-out by construction: at most {max} articles, one generation call,
    a per-article excerpt budget. The response carries the member ids so the
    output is always traceable to its inputs; the synthesis is stored per member
    article (kind="synthesis") with model + prompt-version provenance. The
    output is assistance, never a verdict -- it cites article numbers, and the
    caveat travels in the response.
    """
    if req.article_ids and len(req.article_ids) > _SYNTHESIS_MAX_ARTICLES:
        raise HTTPException(
            status_code=400,
            detail=f"At most {_SYNTHESIS_MAX_ARTICLES} articles per synthesis "
            f"(got {len(req.article_ids)}). Narrow the selection.",
        )

    truncated = False
    total_matched = 0
    total_exact = True  # R864, row 511: False when the search matched more than it ranks (a lower bound)
    segments_not_covered = 0  # row 569: segment files a query synthesis did not read
    past_cap = False  # the cap's own reason, named by ``candidate_cap`` only when it applies
    left_out_deleting = 0  # row 542 (R856 (4)): picked articles of a source whose delete is open, left out and counted
    left_out_unread = 0  # row 720: picked articles whose corpus file could not be read (or is closed), left out and counted
    segments_not_read = 0  # row 720: the segment files those are in (1 while the set is closed: how many is not known)
    from_segment: set[int] = set()  # row 720: the members read from a segment file
    if req.article_ids:
        articles, left_out_deleting, left_out_unread, segments_not_read, from_segment = _explicit_articles(db, req.article_ids)
        total_matched = len(req.article_ids)
        total_exact = not left_out_unread
    elif req.query:
        try:
            # Quarantined out: a bulk run spends real model time per member, and a
            # summary/translation of a link list is a wasted call whose output then
            # sits in the corpus looking like analysis of an article.
            # One past the candidate cap (R864, row 511): whether more articles match than search ranks is then
            # known at no extra query, and the extra id is dropped, so the members chosen are the cap's as before.
            ids = search_ids(db, req.query, MAX_CANDIDATES + 1, exclude_quarantined=True) or []
        except SearchQueryError as exc:
            raise search_query_http_error(exc, "Invalid query: ") from exc
        # How the members are chosen (maintainer asked): the query path takes the
        # search-relevance order from FTS, then the TOP N (the model bound). The
        # frontend lets the user pick the exact members (sent as article_ids) so this
        # silent truncation is no longer the only path.
        if len(ids) > MAX_CANDIDATES:
            ids, total_exact, past_cap = ids[:MAX_CANDIDATES], False, True
        total_matched = len(ids)
        # Row 569 (557's rule): this search reads the main file alone, so while segment files exist their matches are left
        # out and the total is a lower bound, said with how many files were not read.
        from src.database import segment_search as _segsearch

        _segs = _segsearch.active()
        if _segs is not None:
            total_exact, segments_not_covered = False, len(_segs.segments)
        else:
            from src.analytics.corpus_files import segments_closed_with_files

            if segments_closed_with_files():  # row 409: the set is closed while files exist; how many is not known here
                total_exact, segments_not_covered = False, 1
        if len(ids) > _SYNTHESIS_MAX_ARTICLES:
            ids, truncated = ids[:_SYNTHESIS_MAX_ARTICLES], True
        articles = db.query(Article).filter(Article.id.in_(ids)).all()
    else:
        raise HTTPException(status_code=400, detail="Provide article_ids or query.")

    articles = [a for a in articles if a.content]
    if not articles:
        raise HTTPException(status_code=404, detail="No matching articles with content.")

    ordered = sorted(articles, key=lambda x: x.id)
    per_article = max(400, _SYNTHESIS_BUDGET_CHARS // len(ordered))
    parts = []
    members = []
    for i, a in enumerate(ordered, 1):
        src = a.source.display_name if a.source else "unknown source"
        pub = a.published_at.date().isoformat() if a.published_at else "undated"
        parts.append(
            f"[{i}] {a.title or '(untitled)'} ({src}, {pub})\n{a.content[:per_article]}"
        )
        members.append(
            {
                "n": i,
                "id": a.id,
                "title": a.title or "",
                "source": src,
                "published_at": a.published_at.isoformat() if a.published_at else "",
                "url": a.url or "",
                "language": a.language or "",
            }
        )
    excerpts = "\n\n---\n\n".join(parts)
    # Wrap the excerpts with an explicit directive at BOTH ends. A weak instruct model
    # otherwise misread the numbered list and asked "which one should I summarize?"
    # (maintainer 2026-06-21). The instruction is repeated AFTER the excerpts because a
    # small model weights the last instruction most.
    prompt = (
        f"Synthesize ALL {len(ordered)} excerpts below into ONE combined synthesis with "
        "the three labeled parts described in your instructions. Do not ask which one to "
        "use and do not summarize a single excerpt — cover every excerpt together.\n\n"
        f"{excerpts}\n\n"
        f"Now write the combined three-part synthesis of all {len(ordered)} excerpts above, "
        "citing the bracketed source numbers."
    )
    model = req.model or active_model()
    system, prompt_version, prompt_text = _build_prompting(
        "synthesis", output_language=req.output_language, output_lang_code=req.ui_lang
    )

    try:
        result = client.generate(
            prompt, model=model, system=system, keep_alive=_effective_keep_alive()
        )
    except LLMUnavailable as exc:
        raise HTTPException(status_code=503, detail=http_detail(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=http_detail(exc)) from exc

    member_ids = [a.id for a in ordered]
    # Row 720: ``article_analyses`` is a shared-file table keyed to the shared file's articles. A member read from a segment
    # gets no row there (its number names no article in that file, or another one); the response counts them.
    not_stored = sum(1 for a in ordered if a.id in from_segment)
    for a in ordered:
        if a.id in from_segment:
            continue
        db.add(
            ArticleAnalysis(
                article_id=a.id,
                kind="synthesis",
                result=result.text,
                model=result.model,
                prompt_version=prompt_version,
                prompt_text=prompt_text,
                created_at=datetime.now(UTC),
            )
        )
    db.commit()

    return {
        "kind": "synthesis",
        "model": result.model,
        "prompt_version": prompt_version,
        "member_ids": member_ids,
        "member_count": len(member_ids),
        "members": members,
        "total_matched": total_matched,
        "left_out_deleting": left_out_deleting,
        "total_exact": total_exact,
        **({"candidate_cap": MAX_CANDIDATES} if past_cap else {}),
        **({"segments_not_covered": segments_not_covered} if segments_not_covered else {}),
        **({"left_out_unread": left_out_unread, "segments_not_read": segments_not_read} if left_out_unread else {}),
        **({"members_not_stored": not_stored} if not_stored else {}),
        "truncated": truncated,
        "max_articles": _SYNTHESIS_MAX_ARTICLES,
        "result": result.text,
        "caveat": (
            "A synthesis is reading assistance over the listed member articles only -- "
            "it asserts nothing beyond them and may miss nuance; verify against the "
            "stored copies before publication."
        ),
    }


# --------------------------------------------------------------------------- #
#  Bulk summarize / translate over a matched article set (streaming progress)
# --------------------------------------------------------------------------- #
#
# Unlike /synthesize (ONE combined output), bulk runs the local model over EACH
# article independently and stores a per-article result. A local CPU model over many
# articles is slow by nature, so we:
#   * process the WHOLE selection (maintainer 2026-06-20): an explicit id list whole; a search
#     its matches up to the text search's 20,000 best by relevance, and a broader search SAYS
#     it took the best 20,000 (row 1140, R1065: ``cut``). The run is a visible, abortable
#     task-manager job, so the user controls the (long) fan-out.
#   * SKIP work that need not run: a translate run NEVER re-translates and NEVER touches
#     an article already in the target language; summaries skip the already-summarized.
#     The start event reports `to_process` so the user sees how many will actually run.
#   * stream HONEST per-article progress as NDJSON (invariant #20 — never a fabricated
#     bar/ETA; only what actually completed),
#   * rely on the client's per-call kill-switch check (airplane mode aborts loudly),
#   * store each result as its OWN ArticleAnalysis row — kept forever, NEVER replacing
#     a prior one (the latest is shown first; older ones fold away in the reader).
# These rows are NOT keyword-indexed (they live in article_analyses, never in
# articles.content), so bulk output never pollutes the keyword analytics.

# code -> English name (mirrors the frontend _LANG_EN) so a translate run can skip an
# article already written in the target language.
_LANG_EN = {
    "en": "English", "fr": "French", "de": "German", "es": "Spanish", "pt": "Portuguese",
    "ru": "Russian", "ar": "Arabic", "zh": "Chinese", "ja": "Japanese", "hi": "Hindi",
    "bn": "Bengali", "id": "Indonesian", "it": "Italian", "nl": "Dutch",
}


def _translate_label_frame(target_name: str, frame: str, **values) -> dict:
    """A translation task's label as a keyed frame (click-through B17, T11): the target
    goes as its language CODE so the task manager names it in the UI language. A target
    this table cannot map (free text) gets no frame, and the English label stands."""
    tgt = (target_name or "").strip().lower()
    code = next((c for c, name in _LANG_EN.items() if name.lower() == tgt or c == tgt), None)
    if code is None:
        return {}
    return {"label_i18n": frame, "label_vars": {"language": code, **values}}


def _label_target(target_name: str) -> str:
    """The target a task LABEL may show (R672): a language this table knows, by its English name, else a fixed word. The
    target is free text, and a task label is shown by /api/jobs and the terminal panel, so only a closed set goes in it."""
    tgt = (target_name or "").strip().lower()
    code = next((c for c, name in _LANG_EN.items() if name.lower() == tgt or c == tgt), None)
    return _LANG_EN[code] if code else "another language"


def _label_model(model: str | None) -> str:
    """The model a task DETAIL may show (Lane F row 15, R672's twin): a well-formed model name (``_MODEL_RE``, the pull's own
    check), else a fixed word. The name arrives free text in the request, and the detail is shown by /api/jobs and the
    terminal panel."""
    m = (model or "").strip()
    return m if m and _MODEL_RE.match(m) else "(name not shown)"


def _is_target_language(article_lang: str | None, target_name: str) -> bool:
    """True when an article is ALREADY in the translation target (so it is skipped).
    Unknown language -> False (never skip on a guess)."""
    code = (article_lang or "").strip().lower()
    if not code:
        return False
    tgt = (target_name or "").strip().lower()
    return code == tgt or _LANG_EN.get(code, "").lower() == tgt


class BulkLLMRequest(BaseModel):
    op: str  # "summarize" | "translate"
    article_ids: list[int] | None = None
    query: str | None = None
    source: str | None = None
    language: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    target_language: str = "English"
    output_language: str | None = None  # v2 language pin for the summarize op
    ui_lang: str | None = None  # UI language CODE -> native output directive (2026-06-21)
    model: str | None = None
    skip_existing: bool = True
    limit: int = 0  # 0 = no cap (process the whole matched set)


@router.post("/bulk")
def bulk_llm(
    req: BulkLLMRequest,
    db: Session = Depends(get_db),
    client_info: tuple[str, LlmBackend] = Depends(get_llm_client_with_name),
):
    """Summarize OR translate every article in a matched set with the local model.

    Selection mirrors the analysis window: an explicit ``article_ids`` set wins,
    otherwise the search filters (query/source/language/dates) resolve the set. The
    response streams NDJSON: one ``start`` object, one ``item`` per article
    (status = stored | skipped | failed), and a final ``done`` (or an aborted ``done``
    if the local model becomes unavailable mid-run — it won't recover, so we stop).

    B3 (2026-07-24 Session B): generation calls run through the bounded
    concurrency helper (``src.llm.concurrency``) — vLLM gets several requests
    in flight at once (the point of vLLM), Ollama stays serial by default. The
    STORE/STREAM order is always the input order regardless of which item's
    generation finished first (results are processed strictly in sequence per
    chunk), so a stored ``ArticleAnalysis`` never gets attributed to the wrong
    article and re-running with concurrency=1 is byte-identical to before.
    """
    tok, gen, _work_ids = prepare_bulk_run(req, db, client_info)
    # The run outlives its tab (src/api/detached_stream.py): closing the browser no longer stops it; the task manager's Stop does.
    from src.api.detached_stream import detached

    return StreamingResponse(detached(gen, tok, name="oo-llm-bulk"), media_type="application/x-ndjson",
        headers={"X-OO-Task": f"task:{tok}"},  # the page's own Cancel stops the run through the task manager's Stop
    )


# --- The server-side bulk queue (R600's second PR): runs that wait their turn keep waiting, and keep running, with the browser
# closed. The page adds, cancels and reads; src/jobs/llm_bulk_queue.py owns the queue and runs it one at a time.


def _bulk_queue():
    from src.jobs.llm_bulk_queue import get_queue

    return get_queue()


@router.get("/bulk/queue")
def bulk_queue_read() -> dict:
    """The queue as stored on the server: every run waiting, running, paused by a restart, or recently finished, with the counts
    each run reported (done / total / stored / skipped / failed). ``readable`` is False while the corpus is locked."""
    return _bulk_queue().snapshot()


@router.post("/bulk/queue")
def bulk_queue_add(req: BulkLLMRequest) -> dict:
    """Add a run to the end of the queue (its selection is snapshotted now; the articles it covers are frozen when it starts).
    It starts at once when nothing runs ahead of it, unless a restart paused the queue (then the queue's Resume starts it)."""
    from src.jobs.llm_bulk_queue import QueueUnavailable

    try:
        return _bulk_queue().enqueue(req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc, limit=200)) from None
    except QueueUnavailable:
        raise HTTPException(status_code=409, detail="Unlock the corpus first: the queue is stored in it.") from None


@router.post("/bulk/queue/{entry_id}/cancel")
def bulk_queue_cancel(entry_id: int) -> dict:
    """Drop a waiting run, or stop the running one after the articles in flight (what it finished stays stored)."""
    if not _bulk_queue().cancel(entry_id):
        raise HTTPException(status_code=404, detail="No such run waiting or running.")
    return {"cancelled": entry_id}


@router.post("/bulk/queue/resume")
def bulk_queue_resume() -> dict:
    """Carry on a queue a restart paused (the run that was going first, without storing any article twice)."""
    return {"resumed": _bulk_queue().resume()}


@router.post("/bulk/queue/clear-finished")
def bulk_queue_clear_finished() -> dict:
    return {"cleared": _bulk_queue().clear_finished()}


#: How often a queued run in flight looks at its stop while a generation runs (R689 (1)): well inside the shutdown's 5 s deadline.
_STOP_POLL_S = 0.2


#: Side threads a stop abandoned whose model call has not returned yet. A release or stop of the model waits for them (R669:
#: never free the model under a generation), and a queued run starts only once they are gone (one generation at a time).
_ABANDONED_LOCK = threading.Lock()
_ABANDONED = 0


class _GenerationAbandoned(Exception):
    """Raised in an abandoned side thread instead of its next model call: the stop came, so no further call is made."""


class _StopAwareClient:
    """The model client for one batch's side thread: once the batch is abandoned, it refuses every further ``generate``, so a
    long article split into parts stops after the part in flight instead of running every part to the end. ``generate`` is all
    the batch calls (``_run_over_long_text``)."""

    def __init__(self, client, abandoned: threading.Event) -> None:
        self._client = client
        self._abandoned = abandoned

    def generate(self, *args, **kwargs):
        if self._abandoned.is_set():
            raise _GenerationAbandoned("the run stopped")
        return self._client.generate(*args, **kwargs)


def abandoned_generations() -> int:
    """How many abandoned side threads still wait on a model call."""
    with _ABANDONED_LOCK:
        return _ABANDONED


def wait_abandoned_generations(stopped=None, *, log_every_s: float = 900.0, what: str = "") -> bool:
    """Wait until no abandoned model call is left. False when ``stopped()`` came first. Bounded by the one model call each
    abandoned thread still has in flight (its next one is refused); logs while it waits, never gives up on its own."""
    last_log = time.monotonic()
    while abandoned_generations():
        if stopped is not None and stopped():
            return False
        if what and time.monotonic() - last_log >= log_every_s:
            _LOG.warning("%s: still waiting for an abandoned model call to return", what)
            last_log = time.monotonic()
        time.sleep(_STOP_POLL_S)
    return True


def _await_unless_stopped(work, stopped):
    """Run ``work(abandoned)`` in a daemon thread and wait for it, looking at ``stopped()`` every :data:`_STOP_POLL_S`. Its result,
    or ``None`` when the stop came first: ``abandoned`` is then set (the work's client refuses any further model call), the
    thread is counted in :func:`abandoned_generations` until it ends, and whatever it returns is dropped. The work talks only
    to the local model: anything it needs from the settings store is read before (R689, a keyed connection never outlives the
    stop). An exception in ``work`` is raised here, as a direct call would."""
    global _ABANDONED
    box: dict = {}
    done = threading.Event()
    abandoned = threading.Event()

    def _run() -> None:
        global _ABANDONED
        try:
            box["value"] = work(abandoned)
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting caller, never lost in the thread
            box["error"] = exc
        finally:
            with _ABANDONED_LOCK:
                done.set()
                if abandoned.is_set():
                    _ABANDONED -= 1
            if abandoned.is_set() and "error" in box:
                _LOG.info("an abandoned generation ended on %s; its result was dropped", type(box["error"]).__name__)

    if stopped():
        return None  # the stop came before the batch: no model call is made at all
    threading.Thread(target=_run, name="oo-llmbulk-gen", daemon=True).start()
    while not done.wait(_STOP_POLL_S):
        if stopped():
            with _ABANDONED_LOCK:
                if done.is_set():
                    break  # it finished as the stop landed: its result is whole, keep it
                abandoned.set()
                _ABANDONED += 1
            return None
    if "error" in box:
        raise box["error"]
    return box.get("value")


class BulkRunStopped(Exception):
    """A queued run's stop came while it was being prepared (resolving the model, selecting the articles): nothing was
    registered and nothing stored."""


def prepare_bulk_run(
    req: BulkLLMRequest,
    db: Session,
    client_info: tuple[str, LlmBackend],
    *,
    resume_since: datetime | None = None,
    should_stop=None,
):
    """Resolve a bulk run's articles, register its task-manager row and return ``(token, stream, article_ids)``.

    Shared by the streamed ``POST /api/llm/bulk`` and the server-side queue (src/jobs/llm_bulk_queue.py, R600's second PR):
    the stream is the same NDJSON generator either way, so a queued run stores exactly what a streamed one stores. Raises
    ``HTTPException`` (400/404) before anything is registered when the selection is empty or invalid.

    ``resume_since`` is the queue's resume after a restart: an article that already has a result of this kind written at or
    after that moment was stored by this same run before the app stopped, so it is skipped (status ``skipped``, reason
    ``done before the restart``) whatever ``skip_existing`` says. That is what keeps a resumed run from storing an article
    twice, including the one whose result was committed just before the stop could be recorded.

    ``should_stop`` (the server-side queue, R689 (1)): a callable polled WHILE a generation is in flight, so a stop is honoured
    within a fraction of a second rather than after a whole generation (minutes on a CPU model, past the shutdown's 5 s deadline).
    When it answers true, or the run's own task-manager Stop is pressed, the stream ends with one ``stopped`` line and stores
    NOTHING for the article(s) in flight; the abandoned generation finishes in its own thread and its result is dropped, so the
    article is left for the resume (which skips only what was stored)."""
    client_backend_name, client = client_info
    op = (req.op or "").strip().lower()
    if op not in {"summarize", "translate"}:
        raise HTTPException(status_code=400, detail="op must be 'summarize' or 'translate'.")
    # A positive `limit` is an optional explicit bound; the default (<=0) sets none. An explicit id list runs whole. A SEARCH
    # resolves through the text search, which ranks at most its 20,000 best matches (_MAX_FTS_CANDIDATES): a run over a
    # broader search takes those, and says so (row 1140, R1065: ``cut`` on the start and done lines, the queue entry, the page).
    cap = req.limit if (req.limit and req.limit > 0) else None

    # Resolve the article set (the analysis window's own selection logic).
    left_out_deleting = 0
    cut: dict | None = None  # row 1140: set when a search's best matches only were taken
    if req.article_ids:
        seen: set[int] = set()
        ordered: list[int] = []
        for v in req.article_ids:
            if isinstance(v, int) and v not in seen:
                seen.add(v)
                ordered.append(v)
        ids = ordered if cap is None else ordered[:cap]
        requested = len(ids)
        by_id: dict[int, Article] = {}
        for _i in range(0, len(ids), _BULK_ID_CHUNK):
            chunk = ids[_i : _i + _BULK_ID_CHUNK]
            # Row 542 (R856 (4)): an article of a source whose delete is open never reaches the model; counted, never named
            by_id.update({a.id: a for a in db.query(Article).filter(Article.id.in_(chunk)).filter(not_a_stand_in_article())
                          .filter(Article.id.not_in(deleting_ids_select())).all()})
            left_out_deleting += _count_deleting(db, chunk)
        articles = [by_id[i] for i in ids if i in by_id]
    elif any([req.query, req.source, req.language, req.start_date, req.end_date]):
        from src.api.selection_cut import resolve_search

        # Row 1140 (R1065): a search past the text-search cap runs over every match when they fit, else says what it took.
        articles, total, cut = resolve_search(
            db, cap=cap, query=req.query, source=req.source, start_date=req.start_date, end_date=req.end_date,
            language=req.language,
        )
        requested = total
    else:
        raise HTTPException(status_code=400, detail="Provide article_ids or a query/filter.")

    # Snapshot the plain fields the stream needs (+ the article LANGUAGE so a translate run
    # can skip articles already in the target language), so it never depends on the request's
    # ORM session staying open while the (slow) model runs.
    work = [
        (a.id, a.title or "(untitled)", a.content or "", a.language)
        for a in articles
        if a.content
    ]
    if not work:
        from src.api.selection_cut import cut_empty_refusal, refuses_as_cut

        if refuses_as_cut(cut):
            raise HTTPException(status_code=422, detail=cut_empty_refusal(cut))  # row 1140
        raise HTTPException(status_code=404, detail="No matching articles with content.")

    # The backend is the one the client was resolved for: asking again would probe the machine a second time (nvidia-smi and the
    # servers, seconds a stop waits through) and could answer differently (active_model's docstring).
    model = req.model or active_model(client_backend_name)
    if should_stop is not None and should_stop():
        raise BulkRunStopped()
    target = (req.target_language or "English").strip() or "English"
    keep_alive = _effective_keep_alive()
    if op == "summarize":
        kind = "summary"
        system, prompt_version, prompt_text = _build_prompting(
            "summary", output_language=req.output_language, output_lang_code=req.ui_lang
        )
    else:
        kind = "translation"
        system, prompt_version, prompt_text = _build_prompting(
            "translate", target=target, output_lang_code=req.ui_lang
        )

    # skip_existing tops up only what's missing: which of these already have THIS exact
    # result (same kind, and for a translation the same target language)? We never
    # delete or replace — we just avoid recomputing what is already stored.
    already: set[int] = set()
    if req.skip_existing:
        work_ids = [w[0] for w in work]
        for _i in range(0, len(work_ids), _BULK_ID_CHUNK):
            chunk = work_ids[_i : _i + _BULK_ID_CHUNK]
            ex = db.query(ArticleAnalysis.article_id).filter(
                ArticleAnalysis.article_id.in_(chunk),
                ArticleAnalysis.kind == kind,
            )
            if op == "translate":
                ex = ex.filter(ArticleAnalysis.prompt_version == prompt_version)
            already.update(r[0] for r in ex.all())

    # A queued run resumed after a restart: what it stored before the stop is done, whatever skip_existing says.
    resumed: set[int] = set()
    if resume_since is not None:
        work_ids = [w[0] for w in work]
        for _i in range(0, len(work_ids), _BULK_ID_CHUNK):
            chunk = work_ids[_i : _i + _BULK_ID_CHUNK]
            rows = db.query(ArticleAnalysis.article_id, ArticleAnalysis.prompt_version).filter(
                ArticleAnalysis.article_id.in_(chunk),
                ArticleAnalysis.kind == kind,
                ArticleAnalysis.created_at >= resume_since,
            ).all()
            # A translation counts as done only in this run's TARGET (the last ":" part of its prompt version, before the
            # "+<mode>-<parts>" a chunked run appends, _version_with_method). The rest of the version follows the Settings prompt
            # and the prompt constants, either of which can change between the pause and the Resume, and matching it exactly
            # would store this run's own results a second time; for the same reason a summary counts whatever its version (Lane
            # F row 11 asked for the exact match; the double store is the worse outcome, so a result another run wrote meanwhile
            # is skipped too).
            target_tail = ":" + prompt_version.rsplit(":", 1)[-1]
            resumed.update(
                aid for aid, pv in rows
                if op != "translate" or (pv or "").split("+", 1)[0].endswith(target_tail)
            )

    # A translate run NEVER translates an article already in the target language
    # (maintainer 2026-06-20) — unconditional, independent of skip_existing.
    same_lang: set[int] = set()
    if op == "translate":
        same_lang = {w[0] for w in work if _is_target_language(w[3], target)}

    total = len(work)
    # The count that will ACTUALLY run the model (shown up front so the user sees how many
    # articles are subject to translation / summarization): matched minus the already-done
    # (when skipping) and minus the already-in-target-language ones.
    to_process = sum(
        1 for w in work
        if w[0] not in same_lang and w[0] not in resumed and not (req.skip_existing and w[0] in already)
    )
    capped = cut is not None  # row 1140: True when the run takes a search's best matches only (``cut`` says how many)

    # Make the run VISIBLE in the task manager ("is an LLM translating?"): one task
    # for the whole bulk run, progress = articles done / total (the model's REAL
    # work, never a fabricated %). Always finished, even on an early abort.
    from src.monitoring import tasks as _bgtasks

    _verb = "Summarizing" if op == "summarize" else f"Translating → {_label_target(target)}"
    _frame = (
        {"label_i18n": "Summarizing {n} article(s)", "label_vars": {"n": total}}
        if op == "summarize"
        else _translate_label_frame(target, "Translating → {language} {n} article(s)", n=total)
    )
    _tok = _bgtasks.register(
        "llm", f"{_verb} {total} article(s)", detail=f"model {_label_model(model)}", total=total, **_frame,
        detail_i18n="model {model}", detail_vars={"model": _label_model(model)}, cancellable=True,
    )

    def _stream():
        import json as _json

        from src.ai_layer.coordinator import user_batch_hold
        from src.llm.concurrency import concurrency_for, run_concurrent

        def emit(obj: dict) -> str:
            return _json.dumps(obj, separators=(",", ":")) + "\n"

        # The start line comes before the try below, so a close while the run sits here (a Stop landing at once, a client gone)
        # would skip its finish and leave the task row behind with a Stop that does nothing: finish it on that path too.
        try:
          yield emit({
            "event": "start", "op": op, "total": total, "requested": requested, "left_out_deleting": left_out_deleting,
            "to_process": to_process, "already_done": len(already | resumed),
            "same_language": len(same_lang), "capped": capped, "cut": cut, "model": model,
            "target_language": target if op == "translate" else None,
            # PREEMPTION (2026-08-01 ruling 13): this is a USER-initiated batch, so
            # it takes the exclusive hold below and the background-AI coordinator
            # stands down for its duration (every sweep's cursor persists, and the
            # lane resumes on its own afterwards). Announced in the start event so
            # the UI can say so rather than leaving the pause invisible.
            "pauses_background_ai": True,
          })
        except GeneratorExit:
            _bgtasks.finish(_tok)
            raise
        stored = skipped = failed = 0
        left_now = 0  # row 575: dropped during the run, beside the start's left_out_deleting
        from src.database.session import SessionLocal

        # B3: vLLM gets several generations in flight at once; Ollama stays
        # serial (max_workers<=1 is a plain for-loop, byte-identical to before).
        concurrency = concurrency_for(client_backend_name)
        # Read here, in the run's own thread, so a generation's side thread never opens the settings store (R689).
        num_ctx = _configured_num_ctx()

        def _stopped() -> bool:
            return bool((should_stop is not None and should_stop()) or _bgtasks.cancel_requested(_tok))

        # The hold is released in the context manager's `finally`, so an aborted
        # stream (a client disconnect, a model outage mid-run) can never strand the
        # coordinator paused forever.
        try:
         # A generation a stop abandoned may still be finishing its one model call: wait for it, so two never run at once.
         if not wait_abandoned_generations(_stopped):
             yield emit({"event": "stopped", "total": total, "stored": 0, "skipped": 0, "failed": 0})
             return
         with user_batch_hold(f"bulk {op}"):
          with SessionLocal() as s:
            i = 0
            n = len(work)
            live_ai.follow(_tok, kind, to_process)
            while i < n:
                # Gather up to `concurrency` items that actually need a generation
                # call, skipping (inline, no model call) anything already done.
                batch: list[tuple[int, int, str, str]] = []  # (pos, article_id, title, prompt)
                while i < n and len(batch) < concurrency:
                    aid, title, content, _lang = work[i]
                    i += 1
                    pos = i
                    _bgtasks.update(_tok, done=pos)
                    if aid in same_lang:
                        skipped += 1
                        yield emit({"event": "item", "i": pos, "total": total,
                                    "article_id": aid, "title": title, "status": "skipped",
                                    "reason": "already in target language"})
                        continue
                    if aid in resumed:
                        skipped += 1
                        yield emit({"event": "item", "i": pos, "total": total,
                                    "article_id": aid, "title": title, "status": "skipped",
                                    "reason": "done before the restart"})
                        continue
                    if req.skip_existing and aid in already:
                        skipped += 1
                        yield emit({"event": "item", "i": pos, "total": total,
                                    "article_id": aid, "title": title, "status": "skipped"})
                        continue
                    batch.append((pos, aid, title, content))
                if batch:
                    # Row 575 (R856 (4)): a delete opened since the run took its article set leaves out what is still to be
                    # sent. Read in a fresh snapshot (the session's last read may predate the delete's commit); each one
                    # dropped is a skipped item, counted in left_out_deleting, never named.
                    leaving_now = _leaving_now(s, [b[1] for b in batch])
                    if leaving_now:
                        kept_batch: list[tuple[int, int, str, str]] = []
                        for pos, aid, title, content in batch:
                            if aid not in leaving_now:
                                kept_batch.append((pos, aid, title, content))
                                continue
                            skipped += 1
                            left_now += 1
                            yield emit({"event": "item", "i": pos, "total": total, "article_id": aid, "title": title,
                                        "status": "skipped", "source_deleting": True,
                                        "left_out_deleting": left_out_deleting + left_now})
                        live_ai.settled(_tok, len(batch) - len(kept_batch), worked=False)
                        batch = kept_batch
                if not batch:
                    continue

                # RULING 16: a bulk run is a USER-initiated batch, so it must not
                # silently truncate either. Each item goes through the same
                # never-truncate path as the single-article buttons; an item that
                # fits is one call, byte-identical to before, and one that does not
                # becomes several calls for THAT item only -- the concurrency seam
                # is unchanged, it just holds a slot longer.
                def _gen_batch(abandoned=None, batch=batch):
                    gen_client = client if abandoned is None else _StopAwareClient(client, abandoned)
                    return run_concurrent(
                        batch,
                        lambda item: _run_over_long_text(
                            gen_client,
                            op=("summary" if op == "summarize" else "translate"),
                            title=item[2], content=item[3], model=model, system=system,
                            keep_alive=keep_alive, num_ctx=num_ctx,
                        ),
                        max_workers=concurrency,
                    )

                # The streamed route (no ``should_stop``) polls its task-manager Stop the same way, so a Stop never waits for a
                # whole generation there either.
                results = _await_unless_stopped(_gen_batch, _stopped)
                if results is None:
                    # Stopped mid-generation: nothing of this batch is stored; the resume picks the article(s) up again.
                    yield emit({"event": "stopped", "total": total, "stored": stored,
                                "skipped": skipped, "failed": failed,
                                "left_out_deleting": left_out_deleting + left_now})
                    return
                live_ai.settled(_tok, len(batch))
                # Process/store STRICTLY IN ORDER, regardless of which generation
                # actually finished first — a stored ArticleAnalysis always lines
                # up with the right article, and the first LLMUnavailable found
                # walking in order still aborts the run exactly like the serial
                # path did (results computed after it in wall-clock time but
                # earlier in sequence are simply discarded, never stored).
                for (pos, aid, title, _content), res in zip(batch, results, strict=True):
                    if not res.ok:
                        if isinstance(res.error, LLMUnavailable):
                            # Ollama down / model missing / airplane mode — won't recover.
                            yield emit({"event": "done", "total": total, "stored": stored,
                                        "skipped": skipped, "failed": failed,
                                        "left_out_deleting": left_out_deleting + left_now,
                                        "aborted": True, "reason": http_detail(res.error, limit=200)})
                            return
                        failed += 1
                        assert res.error is not None  # a not-ok result always carries its error
                        yield emit({"event": "item", "i": pos, "total": total,
                                    "article_id": aid, "title": title, "status": "failed",
                                    "error": http_detail(res.error, limit=200)})
                        continue
                    text, method = res.value
                    s.add(ArticleAnalysis(
                        article_id=aid, kind=kind, result=text,
                        model=method.get("model") or model,
                        prompt_version=_version_with_method(prompt_version, method),
                        prompt_text=prompt_text,
                        created_at=datetime.now(UTC),
                    ))
                    s.commit()
                    stored += 1
                    live_ai.article_done(kind)
                    yield emit({"event": "item", "i": pos, "total": total,
                                "article_id": aid, "title": title, "status": "stored",
                                "chars": len(text), "parts": method.get("parts", 1)})
          yield emit({"event": "done", "total": total, "stored": stored,
                      "skipped": skipped, "failed": failed, "aborted": False,
                      "left_out_deleting": left_out_deleting + left_now, "cut": cut})
        finally:
            _bgtasks.finish(_tok)

    return _tok, _stream(), [w[0] for w in work]
