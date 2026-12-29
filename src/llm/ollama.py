"""
Local LLM access via Ollama (HTTP only).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Ollama is an external native binary; the app talks to it over HTTP via httpx and
keeps NO heavy ML in-process (no torch/transformers). Privacy: inference is fully
local; no data leaves the machine.

Degrade LOUDLY (PRODUCT_SYNTHESIS §3.7): if Ollama is unreachable or the requested
model is not installed, raise -- never return a fabricated "analysis".
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass

import httpx

from src.monitoring import live_stats
from src.monitoring.live_ai import measured
from src.monitoring.secret_scrub import record_text, scrubbed

# Real, currently-existing Ollama tags suitable for CPU-only single-user use.
# (The previous catalog -- gemma4:e2b, llama4, qwen3.5 -- was hallucinated.)
#
# HONESTY CONTRACT (maintainer direction, 0.0.8): this list goes stale fast.
# CATALOG_AS_OF is shown wherever the catalog appears, and a repo-invariant test
# (tests/test_repo_invariants.py) FAILS once it is older than the freshness
# window -- so every release cycle is forced to re-verify it against
# https://ollama.com/library or knowingly bump the date. `min_ram_gb` powers the
# in-app hardware-fit annotation (it informs the operator's choice, never makes
# it). Always prefer the operator's actually-installed models (live from
# /api/tags) over this suggested list.
CATALOG_AS_OF = "2026-06"
# The Ollama server version this cycle was developed/tested against. We do NOT
# pin or bundle Ollama (it moves fast and is a per-OS native binary); we attest
# what we tested with, and `doctor` shows installed-vs-tested so a drift is
# visible without us pretending to a freshness we can't guarantee.
OLLAMA_TESTED_VERSION = "0.5.x"
MODEL_CATALOG: list[dict] = [
    # === Text generation (summarize / translate / synthesize use plain
    # /api/generate, no tool-calling -> any instruct/chat TEXT model that fits the
    # RAM works). Ordered RECOMMENDED-FIRST: models under OSI-approved permissive
    # licenses (Apache-2.0 / MIT) lead; models whose licenses carry acceptable-use
    # restrictions are listed lower and labelled, so the operator chooses with eyes
    # open. `license` is each model's OWN license (shown in the picker) -- never a
    # statement about the corpus. Verified against https://ollama.com/library this
    # cycle; two unverifiable entries (gemma4:e4b, translategemma:4b) were removed
    # rather than shipped on faith. The runtime can still point at ANY tag via
    # OO_LLM_MODEL / the in-app "pull any tag" box -- this is only the curated list. ===
    # --- Permissive (Apache-2.0 / MIT) — recommended; Mistral PRIORITISED (remark 1,
    #     maintainer 2026-06-24); tags maintainer-named, sizes advisory (verify on a
    #     networked box). Pick a smaller model if your RAM (min_ram_gb) is lower. ---
    {"tag": "mistral:7b", "size": "~4.4 GB", "min_ram_gb": 8, "license": "Apache-2.0", "note": "Mistral 7B — prioritised; runs on ~8 GB RAM; Apache-2.0"},
    {"tag": "mistral-small:latest", "size": "~14 GB", "min_ram_gb": 24, "license": "Apache-2.0", "note": "Mistral Small 3.x (~24B) — prioritised; capable but needs ~24 GB RAM; Apache-2.0"},
    {"tag": "granite4:350m", "size": "~0.3 GB", "min_ram_gb": 4, "license": "Apache-2.0", "note": "IBM Granite 4.0 — tiny (350M); simple tasks; Apache-2.0"},
    {"tag": "qwen3:1.7b", "size": "~1.4 GB", "min_ram_gb": 4, "license": "Apache-2.0", "note": "Alibaba Qwen3 (1.7B) — small & permissive; Apache-2.0"},
    {"tag": "granite4:micro", "size": "~2.1 GB", "min_ram_gb": 8, "license": "Apache-2.0", "note": "IBM Granite 4.0 — small (3.4B, hybrid); Apache-2.0"},
    {"tag": "granite4.1:3b", "size": "~2 GB", "min_ram_gb": 8, "license": "Apache-2.0", "note": "IBM Granite 4.1 — multilingual (3B); Apache-2.0"},
    # Licence read from the model card 2026-07-29 (apache-2.0, ungated) and tag read
    # from ollama.com/library — so it meets this list's verification bar. Needs Ollama
    # 0.13.1+, which is NEWER than OLLAMA_TESTED_VERSION; stated in the note rather than
    # discovered through a failed pull. Card names 11 languages; ru/hi/bn/id/th/vi/el/sr/mr
    # are not among them.
    {"tag": "ministral-3:3b-instruct-2512-q4_K_M", "size": "~3.0 GB", "min_ram_gb": 8, "license": "Apache-2.0", "note": "Mistral Ministral 3 (3B) — fits 8 GB VRAM; needs Ollama 0.13.1+; Apache-2.0; card names 11 languages (not ru/hi/bn/id/th/vi/el/sr/mr)"},
    # The app's DEFAULT since 2026-07-30 (see DEFAULT_MODEL). Tag, size, quant list and
    # digest read from ollama.com/library that day; the library publishes only q4_K_M,
    # q8_0 and fp16 for this model — there is no Q5_K_M there (see the entry below).
    # Multimodal (8.4B LM + 0.4B vision encoder); this blob bundles the vision projector,
    # though nothing in this app calls vision — summarize/translate/synthesize/triage/
    # source-tags/perception are all text.
    {"tag": "ministral-3:8b-instruct-2512-q4_K_M", "size": "~6.0 GB", "min_ram_gb": 16, "max_vram_gb": 8, "license": "Apache-2.0", "note": "Mistral Ministral 3 (8B) — the app's default; needs Ollama 0.13.1+; Apache-2.0; card names 11 languages but says 'dozens of languages, including' (non-exhaustive)"},
    # The Q5_K_M the maintainer asked for. It exists ONLY as a GGUF file in Mistral's own
    # repo, not on ollama.com/library, so it is reachable through Ollama's hf.co
    # passthrough. Listed rather than defaulted, with its gaps stated: (a) nobody has run
    # this pull, so that the tag RESOLVES is unverified — the file's existence and size
    # are verified, which is not the same claim; (b) the passthrough resolves one quant
    # file and almost certainly does NOT fetch the separate 858 MB mmproj, so vision is
    # likely lost (irrelevant here — see above — but stated rather than discovered).
    # Same size as the q4_K_M above because that one spends its budget on the vision
    # projector and this one spends it on text precision.
    {"tag": "hf.co/mistralai/Ministral-3-8B-Instruct-2512-GGUF:Q5_K_M", "size": "~6.06 GB", "min_ram_gb": 16, "max_vram_gb": 8, "license": "Apache-2.0", "note": "Mistral Ministral 3 (8B, Q5_K_M) — higher-precision text than the library q4_K_M; pulled from Mistral's own GGUF repo via hf.co passthrough. UNVERIFIED: the file exists (6.06 GB) but this pull has not been run; vision projector likely not fetched."},
    {"tag": "qwen3:4b", "size": "~2.6 GB", "min_ram_gb": 8, "license": "Apache-2.0", "note": "Alibaba Qwen3 (4B) — balanced & permissive; Apache-2.0"},
    {"tag": "phi4-mini", "size": "~2.5 GB", "min_ram_gb": 8, "license": "MIT", "note": "Microsoft Phi-4-mini (3.8B) — MIT"},
    {"tag": "olmo2:7b", "size": "~4.5 GB", "min_ram_gb": 8, "license": "Apache-2.0", "note": "Allen AI OLMo 2 (7B) — fully open; Apache-2.0"},
    {"tag": "granite4.1:8b", "size": "~5 GB", "min_ram_gb": 8, "license": "Apache-2.0", "note": "IBM Granite 4.1 — multilingual (8B), RAG/tools; Apache-2.0"},
    {"tag": "phi4", "size": "~9 GB", "min_ram_gb": 16, "license": "MIT", "note": "Microsoft Phi-4 (14B) — MIT; needs ~16 GB"},
    {"tag": "gpt-oss:20b", "size": "~14 GB", "min_ram_gb": 16, "license": "Apache-2.0", "note": "OpenAI gpt-oss — 20B MoE reasoning; needs ~16 GB; Apache-2.0"},
    # --- Use-restricted licenses (kept available, NOT recommended as defaults) ---
    {"tag": "gemma3:1b", "size": "~0.8 GB", "min_ram_gb": 4, "license": "Gemma (use restrictions)", "note": "Google Gemma 3 (1B) — Gemma license, use restrictions"},
    {"tag": "gemma3:4b", "size": "~3.3 GB", "min_ram_gb": 8, "license": "Gemma (use restrictions)", "note": "Google Gemma 3 (4B) — Gemma license, use restrictions"},
    {"tag": "llama3.2:1b", "size": "~1.3 GB", "min_ram_gb": 4, "license": "Llama Community (use restrictions)", "note": "Meta Llama 3.2 (1B) — Llama Community License, use restrictions"},
    {"tag": "llama3.2:3b", "size": "~2 GB", "min_ram_gb": 8, "license": "Llama Community (use restrictions)", "note": "Meta Llama 3.2 (3B) — Llama Community License, use restrictions"},
    {"tag": "nemotron-mini", "size": "~2.7 GB", "min_ram_gb": 8, "license": "NVIDIA Open Model License", "note": "NVIDIA Nemotron Mini (4B) — NVIDIA Open Model License"},
    # === Embedding models: downloadable here, but the app's summarize / translate /
    # synthesize features do NOT use them (they are for semantic search / RAG, a
    # future capability). Labelled `kind: embedding` so the picker says so. ===
    {"tag": "embeddinggemma", "size": "~0.6 GB", "min_ram_gb": 4, "kind": "embedding", "license": "Gemma (use restrictions)", "note": "Google EmbeddingGemma (308M) — text embeddings; not used by summarize/translate"},
    {"tag": "nomic-embed-text-v2-moe", "size": "~1 GB", "min_ram_gb": 4, "kind": "embedding", "license": "Apache-2.0", "note": "Nomic Embed v2 MoE — multilingual embeddings (~100 languages); not used by summarize/translate"},
    {"tag": "bge-m3", "size": "~1.2 GB", "min_ram_gb": 4, "kind": "embedding", "license": "MIT", "note": "BAAI BGE-M3 — multilingual embeddings; not used by summarize/translate"},
]

# --------------------------------------------------------------------------- #
#  One-click Ministral (maintainer request 2026-07-29)
# --------------------------------------------------------------------------- #
# LICENCE BLOCKER CLEARED 2026-07-29. docs/design/AI_LAYER_STRATEGY_2026-07-29.md §2.4
# required "one page fetch of the model card" before any catalog entry, because the
# Apache-2.0 finding was single-sourced and the PREVIOUS generation (Ministral
# 8B-Instruct-2410) shipped under the non-commercial Mistral Research License. The
# maintainer performed that fetch: all three Ministral 3 cards (3B/8B/14B) carry
# `license: apache-2.0` in the README YAML and the verbatim line "This model is
# licensed under the Apache 2.0 License." The repos are ungated (no consent banner,
# no extra_gated_fields; an anonymous README fetch succeeded).
#
# So this is now a NORMAL catalog entry, held to the same bar as its peers -- it is
# listed in MODEL_CATALOG above rather than kept in quarantine.
#
# TAG CORRECTION, recorded because the earlier code asserted the opposite: the short
# form `ministral-3:3b` DOES exist and carries the SAME digest (f04aa1c738f6) as
# `ministral-3:3b-instruct-2512-q4_K_M` -- one image, two names. The long form is kept
# because it pins the quantisation explicitly; the short form is not "unverifiable", it
# is simply less specific.
#
# `ministral-3:latest` resolves to the 8B image (6.0 GB, q4_K_M, digest 1922accd5827 —
# the same blob as `ministral-3:8b` and `ministral-3:8b-instruct-2512-q4_K_M`), re-checked
# 2026-07-30. This used to be recorded as a warning ("do NOT use :latest") back when the
# 8B was the wrong model to land on; since 2026-07-30 the 8B IS the default, so it is
# recorded as a plain fact instead. Still prefer the explicit tag over `:latest`: a bare
# name silently follows whatever upstream re-points it at, which for a 6 GB download is
# a surprise worth not having.
MINISTRAL_TAG = "ministral-3:3b-instruct-2512-q4_K_M"
# The vLLM (GPU) counterpart. The model card states the 3B is "capable of fitting in
# 8GB of VRAM in FP8", and ships a vllm serve command requiring vllm >= 0.12.0 (our pin
# is 0.26.0). The 8B does NOT fit 8 GB in any published build: its FP8 weights are ~9 GB
# and the only 4-bit AWQ build reports 13.4 GB at runtime.
MINISTRAL_VLLM_MODEL = "mistralai/Ministral-3-3B-Instruct-2512"
# Ollama's own model page states this requirement. Our OLLAMA_TESTED_VERSION is 0.5.x,
# so an operator on the tested version CANNOT run it -- stated rather than discovered
# through a failed pull.
MINISTRAL_MIN_OLLAMA = "0.13.1"
#: When the Ministral identifiers below were last verified on a live page.
#:
#: This constant INHERITS the dated-registry duty that ``BENCH_ROSTER_AS_OF`` used to
#: carry. The roster it lived in held eight models and existed to compare them; the
#: 2026-08-12 ruling ("Ministral 3 3B throughout the entire app, drop all others") left
#: it with one row, so the roster went and its one surviving row's provenance came here.
#:
#: The duty is unchanged and is the reason this is a constant rather than a comment:
#: BOTH hosts 403 from the build sandbox, so the session that edits these strings can
#: never re-verify them, and a stale identifier has to be caught by a freshness test
#: rather than by an operator's failed download.
MINISTRAL_AS_OF = "2026-08"
#: The Hugging Face half of the same model, for vLLM. Ollama serves a q4_K_M image and
#: vLLM serves safetensors; they are not interchangeable, and neither identifier is
#: derivable from the other, so both are recorded rather than one being constructed.
MINISTRAL_HF: dict = {
    "repo": MINISTRAL_VLLM_MODEL,
    "verification": "fetched",
    "gated": False,
    # Apache-2.0, but the card adds a third-party-rights rider. Recorded because
    # "Apache-2.0" alone would overstate how unencumbered it is.
    "licence": "Apache-2.0 (card adds a third-party-rights rider)",
    "params": "4B total (3.4B language model + 0.4B vision encoder)",
    "context_length": 262144,
    "precision": "FP8 by default; a separate BF16 repo exists",
    "card_url": "https://huggingface.co/mistralai/Ministral-3-3B-Instruct-2512",
    # From search results rather than the file tree — said so, because the two can
    # differ and the difference is the operator's disk.
    "size": "~4.67 GB safetensors (from search results, not the file tree)",
}
MINISTRAL_SUGGESTION: dict = {
    "tag": MINISTRAL_TAG,
    "size": "~3.0 GB",
    "min_ram_gb": 8,
    "max_vram_gb": 8,
    "vllm_model": MINISTRAL_VLLM_MODEL,
    "min_ollama": MINISTRAL_MIN_OLLAMA,
    "license": "Apache-2.0",
    "verification": "licence read from the model card 2026-07-29; tag read from ollama.com/library",
    "note": (
        "Mistral Ministral 3 (3B, q4_K_M) — ~3.0 GB, fits under 8 GB VRAM. Apache-2.0, "
        "ungated. GPU users: mistralai/Ministral-3-3B-Instruct-2512 fits 8 GB in FP8."
    ),
    "caveats": [
        f"Requires Ollama {MINISTRAL_MIN_OLLAMA} or newer (this cycle was tested against "
        f"{OLLAMA_TESTED_VERSION}).",
        # CORRECTED 2026-07-29: the earlier text claimed only ar/zh/ja/ko were named. The
        # card actually enumerates ELEVEN languages. The substantive gap is unchanged and
        # is what matters for this corpus -- none of ru/hi/bn/id/th/vi/el/sr/mr is named,
        # though the card does say "dozens of languages", so they are unenumerated and
        # unbenchmarked rather than stated unsupported.
        "Card names 11 languages (en fr es de it pt nl zh ja ko ar). Not named: "
        "ru, hi, bn, id, th, vi, el, sr, mr — unenumerated, not stated unsupported.",
    ],
}
# The app's default OLLAMA model tag (a fallback when the operator has not chosen one
# in Settings). Override with OO_LLM_MODEL.
#
# RULED 2026-07-30 (maintainer): Ministral 3 8B replaces granite4:micro as the default.
# The previous default was chosen to be "low-spec-friendly"; that constraint is dropped
# by the same ruling, which scopes local inference to machines with a DEDICATED GPU (or
# Apple Silicon's unified memory) — on a GPU-less laptop inference is impractically slow
# whatever the model, so sizing the default down bought nothing real.
#
# 6.0 GB, Apache-2.0, ungated. Needs Ollama MINISTRAL_MIN_OLLAMA or newer.
#
# QUANT, stated because it is NOT what was asked for: the maintainer asked for Q5_K_M.
# ollama.com/library publishes NO Q5_K_M for any Ministral-3 size — only q4_K_M, q8_0
# and fp16 (checked 2026-07-30). A Q5_K_M does exist in Mistral's own GGUF repo and is
# listed in MODEL_CATALOG as a hf.co passthrough, but nobody has yet confirmed that the
# passthrough tag actually PULLS, and an unverified tag as the default would break every
# fresh install. So the verified library tag is the default and the Q5_K_M is one click
# away in the picker, carrying its own honest status. Promote it here once a real
# `ollama pull` confirms it.
# RULED 2026-08-12 (maintainer), SUPERSEDING the 2026-07-30 8B ruling recorded above:
# **Ministral 3 *3B* is the model, throughout the entire app.** The 8B history is kept
# above because it explains how the constant got here, not because it still applies.
#
# WHAT DECIDED IT. A 48-item, 14-model field translation probe (2026-08-12) put the 3B
# first on the one thing measurable without reference translations — did it answer in
# the language it was asked for: 98% on vLLM, 97% of them foreign-to-foreign, and zero
# instances of the disqualifying failure (silently returning the source unchanged, which
# two Gemma-family models did on 11-13% of items).
#
# THE STRUCTURAL REASON, which outlives that measurement: until now this constant was
# the 8B while the vLLM default below was the 3B, so THE TWO BACKENDS SERVED DIFFERENT
# MODELS. Every cross-backend comparison was therefore measuring two variables at once,
# and an operator moving between backends silently changed model as well as runtime. One
# model on both sides is what makes "is vLLM faster than Ollama here" a question with an
# answer.
#
# It also removes the 8B's own footnote: the 8B does not fit 8 GB of VRAM in any
# published vLLM build (see MINISTRAL_VLLM_MODEL), so the previous default could never
# have been served by both backends on the reference machine anyway.
#
# An operator who wants something else sets OO_LLM_MODEL or the Settings override; that
# path is unchanged and is deliberately kept (see the advanced model field in Settings →
# AI). The DEFAULT is not a menu.
DEFAULT_MODEL = os.getenv("OO_LLM_MODEL", MINISTRAL_TAG)

# The app's default VLLM model — a SEPARATE identifier, never the Ollama tag above.
#
# The two backends consume different artifacts of the same model and their quantisation
# vocabularies do not translate: Ollama takes GGUF tags (Q4_K_M/Q5_K_M/…), vLLM takes a
# HuggingFace safetensors repo (awq/gptq/fp8/…). Handing an Ollama tag to vLLM cannot
# work, which is exactly what api/llm.py::active_model did on its fallback path before
# this constant existed.
#
# This is the 3B, DELIBERATELY, on the same evidence recorded at MINISTRAL_VLLM_MODEL
# above: the 8B does not fit 8 GB of VRAM in any published vLLM build. Re-verified
# 2026-07-30 — the only 4-bit AWQ build is 7.18 GB of weights (~6.69 GiB resident,
# because the vision tower, the multimodal projector, lm_head and the embedding table
# all stay BF16 through 4-bit quantisation) and OOMs at startup on an 8 GB card. So on
# an 8 GB GPU the honest split is: 8B through Ollama for one-at-a-time quality work,
# 3B through vLLM where its concurrency actually pays (the corpus-wide sweeps).
DEFAULT_VLLM_MODEL = os.getenv("OO_VLLM_MODEL", MINISTRAL_VLLM_MODEL)


def total_ram_gb() -> float | None:
    """Total physical RAM in GB (for hardware-fit hints), or None if unknown."""
    try:
        import psutil

        return round(psutil.virtual_memory().total / (1024**3), 1)
    except Exception:  # noqa: BLE001 - a hint is optional, never fatal
        return None


def annotate_catalog(ram_gb: float | None = None) -> list[dict]:
    """The catalog with a per-model hardware-fit hint based on total RAM.

    'fits' / 'tight' / 'too_large' / 'unknown' -- advisory only. We never hide a
    model or decide for the operator; we annotate so they can choose well.
    """
    ram = total_ram_gb() if ram_gb is None else ram_gb
    out = []
    for m in MODEL_CATALOG:
        need = m.get("min_ram_gb")
        if ram is None or need is None:
            fit = "unknown"
        elif ram >= need:
            fit = "fits"
        elif ram >= need * 0.75:
            fit = "tight"
        else:
            fit = "too_large"
        # kind defaults to "text" (usable by summarize/translate); an "embedding"
        # entry overrides it via **m, so the picker can label it honestly.
        out.append({"kind": "text", **m, "fit": fit})
    return out


class LLMError(Exception):
    """Base class for LLM failures."""


class LLMUnavailable(LLMError):
    """Ollama is unreachable, or the requested model is not installed."""


class RemoteModelRefused(LLMUnavailable):
    """The model runs on Ollama's cloud (or another host), so a prompt would leave this computer (R671, ``src/llm/remote_models.py``).

    A subclass of :class:`LLMUnavailable`, so every caller that already degrades loudly when the AI is unavailable does so here too.
    """


# An HTTP status line says a call failed; the RESPONSE BODY says why. Both local
# backends answer a failure with a JSON body naming the cause ("model requires more
# system memory than is available", "This model's maximum context length is ..."),
# and httpx's HTTPStatusError string carries only the status and the URL. Reporting
# the status alone turns a diagnosable failure into a dead end -- a whole bench run
# of five models produced nothing but "Server error '500'" with the reason discarded
# at this line (2026-08-10). Read the body here, once, for every call site.
_ERR_BODY_MAX = 400


def _http_reason(exc: httpx.HTTPStatusError) -> str:
    """The server's own explanation, bounded, or an empty string when it gave none.

    Empty means the body was absent or unreadable -- never a fabricated reason, and
    the caller still reports the status, so a silent body degrades to today's message
    rather than to nothing.
    """
    try:
        raw = exc.response.text or ""
    except Exception:  # a streamed/closed response has no readable text
        return ""
    # scrubbed BEFORE the strip: a held passphrase with leading or trailing whitespace at the edge of the body would otherwise lose it first
    body = scrubbed(raw).strip()
    if not body:
        return ""
    try:
        import json as _json

        parsed = _json.loads(body)
        if isinstance(parsed, dict):
            # Ollama: {"error": "..."}; OpenAI-compatible: {"error": {"message": "..."}}
            err = parsed.get("error")
            if isinstance(err, dict):
                body = str(err.get("message") or err)
            elif err is not None:
                body = str(err)
    except ValueError:
        pass  # a non-JSON body is still the server's own words -- keep it verbatim
    # scrubbed BEFORE the whitespace is folded and BEFORE the cut: a fold rewrites a key that holds a tab or a run of spaces, and a cut
    # that lands inside a key keeps its first characters
    body = " ".join(scrubbed(body).split())
    return body[:_ERR_BODY_MAX] + "…" if len(body) > _ERR_BODY_MAX else body


#: The separator between the status line and the server's own words. Public because
#: :func:`bounded_error` has to find the reason again to protect it from a budget.
REASON_SEP = " — "


#: Any ``scheme://...`` run of text, as an error quotes an address: up to whitespace or a quote.
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s'\"<>]+")


def _raw_url_masked(text: str, exc: BaseException | None = None) -> str:
    """``text`` with every address in it written as :func:`shown_address` shows it (row 236, R734): the request's own
    address wherever httpx quoted it ("... for url 'http://user:pw@...'"), a redirect's ``Location`` httpx adds after it,
    and any address an exception with no request quotes. Text that is not an address is returned unchanged. NEVER raises;
    an address that cannot be shown is withheld."""
    try:
        try:
            url = str(exc.request.url) if exc is not None else ""  # type: ignore[attr-defined]  # httpx.HTTPError
        except Exception:  # noqa: BLE001 - not an httpx error, or one with no request: the pass below still runs
            url = ""
        if url:
            text = text.replace(url, shown_address(url))
        return _URL_IN_TEXT.sub(lambda m: shown_address(m.group(0)), text)
    except Exception:  # noqa: BLE001 - a text that cannot be checked is not shown
        return "(a message quoting an address that could not be shown)"


def raise_for_status(resp: httpx.Response) -> None:
    """``resp.raise_for_status()``, the error's OWN words already masked (row 236, security read).

    httpx's status text quotes the request's full address, password and query included. The clients raise their own
    sentence ``from`` it, so a log of that sentence prints this exception too (``log_failure`` renders the whole chain), and a
    masked outer sentence alone left the raw address in the traceback. Masking the words where the exception is made covers
    every reader of the chain. Only the text changes: the response, the request and the type are httpx's own."""
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        exc.args = (_raw_url_masked(str(exc), exc), *exc.args[1:])
        raise


#: The most the list of loaded models may weigh, and the longest its body may go on arriving once it has begun: some hundred bytes a
#: model, read every few seconds while the live statistics are open, from whatever program listens at that address.
_LIST_MAX_BYTES, _LIST_MAX_S = 1024 * 1024, 5.0


def error_text(exc: BaseException) -> str:
    """:func:`record_text` of an httpx failure, the request's address masked (row 236): what the clients' "not reachable"
    sentences carry."""
    return _raw_url_masked(record_text(exc), exc)


def _status_line(exc: httpx.HTTPStatusError) -> str:
    """httpx's message WITHOUT its trailing "For more information check: <MDN URL>".

    That second line is 88 characters pointing at a generic explainer for the status
    code -- the least informative text that could occupy space in a diagnostic. It is
    free in a log and expensive in a bounded field report: at the bench's 300-character
    budget it was 29% of the whole message, and the reason it displaced was
    "llama-server binary not found (checked: /usr/loca…", cut exactly where the paths
    a reader needs would have started (2026-08-11 bench run).
    """
    text = _raw_url_masked(str(exc), exc)
    cut = text.find("\nFor more information check:")
    return text[:cut] if cut != -1 else text


def _http_error_text(exc: httpx.HTTPStatusError) -> str:
    """``<status line> — <the server's reason>``, or just the status line."""
    reason = _http_reason(exc)
    line = _status_line(exc)
    # The server's own words enter an ``LLMError`` here, so they are scrubbed here: a backend can echo the request, and every job that
    # stores the error then holds text that is already clean (failing closed: a text that cannot be checked is withheld whole).
    return scrubbed(f"{line}{REASON_SEP}{reason}" if reason else line)


def bounded_error(exc: BaseException, limit: int = 300) -> str:
    """``<Type>: <message>`` within ``limit`` characters, REASON FIRST.

    A naive ``str(exc)[:limit]`` spends the budget in the order the message happens to
    be written, and for an HTTP failure that order is exactly backwards: the status
    line and the URL come first, the server's explanation last. The 2026-08-11 bench
    run recorded ten Ollama task failures whose stored detail ended at
    ``"...llama-server binary not found (checked: /usr/loca"`` -- the diagnosis
    survived the exception (that fix works) and was then destroyed by the truncation
    at the other end of the same pipeline. In the latency task, whose budget is 200,
    the reason did not appear at all.

    So the reason keeps the budget and the context buys what is left. Both halves are
    elided with "…" rather than cut silently, and a message with no reason separator
    truncates from the head exactly as before -- this only changes messages that HAVE
    a reason to protect.
    """
    head = f"{type(exc).__name__}: "
    # The words go through the one scrub BEFORE they are cut (a cut can split a held passphrase); a database driver is its class only.
    return head + reason_first(_raw_url_masked(record_text(exc, typed=False), exc), max(1, limit - len(head)))


#: Phrases a backend uses when a prompt does not fit its context window. Matched
#: case-insensitively against the server's own words, which :func:`_http_reason`
#: already recovers from the response body.
_CONTEXT_OVERFLOW_MARKERS = (
    "maximum context length",  # vLLM / OpenAI-compatible
    "context length exceeded",
    "reduce the length of the messages",
    "too many tokens",
    "exceeds the maximum",
)


def is_context_overflow(error: object) -> bool:
    """True when a failure means "this prompt is longer than the window".

    THE POINT IS THAT IT IS NOT AN OUTAGE. The sweep loops catch ``LLMError`` and treat
    every instance as a backend that might come back: they sleep, back off, and retry
    the SAME batch up to ten times. That is right for a connection refused and wrong
    here -- an oversized prompt is deterministic, so the same batch re-sent unchanged
    fails identically, and a field run spent ten minutes proving it before ending the
    whole sweep in ``state=error``.

    Deliberately matched on the SERVER'S WORDS rather than on the status code: a 400 is
    also how a backend reports a malformed request, which is a different fault with a
    different answer, and Ollama reports the same overflow with a 500. The words are
    what distinguish the case; the code does not.
    """
    if error is None:
        return False
    text = str(error).lower()
    return any(marker in text for marker in _CONTEXT_OVERFLOW_MARKERS)


def reason_first(message: str, room: int) -> str:
    """``message`` within ``room`` characters, protecting the part after
    :data:`REASON_SEP`.

    Split out of :func:`bounded_error` so the RETRY line can use it too. It could not,
    and the cost was a field report: a vLLM context-length refusal reads
    ``Client error '400 Bad Request' for url 'http://…/v1/chat/completions' — This
    model's maximum context length is 2048 tokens. However, you requested 2940 tokens
    (2616 in the messages, 324 in the completion).`` A head truncation at 200 lands at
    character 199 -- one past the full stop after "2048 tokens." -- so the operator saw
    a sentence that reads as a statement about the MODEL and never the clause naming
    our own prompt as the thing that overflowed. The status line and the URL, which say
    nothing, kept the whole budget.
    """
    msg = " ".join((message or "").split())
    if len(msg) <= room:
        return msg
    if REASON_SEP in msg:
        context, reason = msg.split(REASON_SEP, 1)
        # The reason alone fills the budget: keep its START (which names the cause)
        # and drop the status line entirely. Keeping its tail would preserve the
        # least useful end of a long traceback.
        if len(reason) + len(REASON_SEP) >= room:
            return reason[: room - 1] + "…"
        keep = room - len(reason) - len(REASON_SEP)
        if len(context) > keep:
            context = context[: max(0, keep - 1)] + "…"
        return context + REASON_SEP + reason
    return msg[: room - 1] + "…"


def _is_loopback_url(url: str) -> bool:
    """True if url's host is a loopback literal (127.0.0.0/8, ::1) or exactly ``localhost`` (R767).

    Uses ``ipaddress`` for the numeric case (never a string prefix match -- ``127.0.0.1.evil.example`` resolves to
    whatever the attacker's DNS returns). The aliases ``ip6-localhost``, ``ip6-loopback`` and ``localhost.localdomain``
    are NOT accepted any more: they are local only when the hosts file says so. ``localhost``'s own answer is checked
    on the socket (:mod:`src.llm.loopback`). THE rule lives in :mod:`src.llm.loopback`; this name stays for its callers.
    """
    from src.llm.loopback import is_loopback_url

    return is_loopback_url(url)


def _require_loopback(url: str, *, setting: str = "OO_OLLAMA_URL") -> None:
    """Refuse a non-loopback local-AI URL (privacy: LLM egress must stay on the machine).

    Inference is fully local by design; ``OO_OLLAMA_URL`` (or ``OO_VLLM_URL``, named by
    ``setting``) pointing at a remote host would silently send corpus text off the machine.
    Allow only loopback hosts so a misconfiguration fails loudly instead of leaking.
    (Skipped when a client is injected — tests drive an in-memory MockTransport with no
    real egress.) THE one loopback refusal for the local AI: the clients and the vLLM
    port probe share its rule (`_loopback_refusal`), so it cannot drift between them (R762).
    """
    reason = _loopback_refusal(url, setting=setting)
    if reason is not None:
        raise LLMError(reason)


def shown_address(url: str) -> str:
    """A local-AI address as a status answer, a refusal or an error sentence shows it (row 236, R734): the userinfo masked,
    every query value but an allowlisted harmless one masked, the fragment dropped -- ``fetch_verdict.reported_url``, the
    rule every report and log line already follows. The request itself still uses the address as written. NEVER raises."""
    try:
        from urllib.parse import urlsplit

        from src.ingest.fetch_verdict import reported_url

        if "@" in url and "@" not in urlsplit(url).netloc:
            # An "@" past the address's authority: a password holding "/", "?" or "#" ends the authority early, so the parse
            # sees no userinfo and would show the password as a path or a query (security read of row 236).
            return "(an address with sign-in details, not shown)"
        return reported_url(url) or ""
    except Exception:  # noqa: BLE001 - written from inside answers and failures; an address that cannot be read is withheld
        return "(an address that could not be shown)"


def _loopback_refusal(url: str, *, setting: str = "OO_OLLAMA_URL") -> str | None:
    """The reason ``url`` is refused by :func:`_require_loopback`, or ``None`` when it is on this computer.

    The same rule as a sentence, for a caller that must ANSWER with the refusal rather than raise it (the vLLM port
    probe, R762). One rule, two shapes: ``_require_loopback`` raises exactly this text. An alias names the literal to
    use instead (R767).
    """
    from src.llm.loopback import loopback_refusal

    return loopback_refusal(url, setting=setting)


def _loopback_transport() -> httpx.HTTPTransport:
    from src.llm.loopback import LoopbackTransport

    return LoopbackTransport()


@dataclass
class GenerationResult:
    model: str
    text: str
    prompt_eval_count: int | None = None
    eval_count: int | None = None
    # Ollama's OWN measured timing (nanoseconds), passed through VERBATIM when present —
    # the raw material for the keyword-triage cost/ETA computation (planning §8) and any
    # honest throughput measurement. Absent (older Ollama / a non-timing response) = None,
    # never a fabricated 0. Additive: every existing GenerationResult(...) call omits these.
    total_duration: int | None = None
    load_duration: int | None = None
    prompt_eval_duration: int | None = None
    eval_duration: int | None = None


class OllamaClient:
    """Thin, honest HTTP client for a local Ollama server."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float = 120.0,
        client: httpx.Client | None = None,
        connect_timeout: float | None = None,
    ):
        # The getenv default is bound to a named local rather than inlined: mypy 2.3
        # types `x or os.getenv(k, "d")` as `str | None` even though the two-argument
        # getenv cannot return None. Same call, same value, same empty-string
        # semantics -- only the checker's view changes.
        env_url: str = os.getenv("OO_OLLAMA_URL", "http://127.0.0.1:11434")
        self.base_url = (base_url or env_url).rstrip("/")
        # What answers and error sentences show (row 236, R734): sign-in details and query values masked.
        self.shown_url = shown_address(self.base_url)
        self.timeout = timeout
        # Enforce loopback only when WE open the socket. An injected client (tests)
        # may use a MockTransport with a non-loopback nominal URL and never egress.
        if client is None:
            _require_loopback(self.base_url)
        # ``connect_timeout`` caps the connect alone (the liveness probe's, row 141); the reply keeps the whole ``timeout``.
        limits = timeout if connect_timeout is None else httpx.Timeout(timeout, connect=min(timeout, connect_timeout))
        # trust_env=False (R770): the connection is always direct; with trust_env on, httpx routes even http://127.0.0.1
        # through HTTP_PROXY / ALL_PROXY when NO_PROXY does not name it, and prompts would reach that proxy.
        # R767: every request runs inside the loopback-only scope, so ``localhost``'s answer is checked on the socket.
        self._client = client or httpx.Client(base_url=self.base_url, timeout=limits, transport=_loopback_transport(), trust_env=False)

    # -- network kill switch ----------------------------------------------- #

    def _check_kill_switch(self, *, clearnet: bool = False) -> None:
        """Refuse an Ollama call while the global kill switch (airplane mode) is engaged
        -- but only for calls whose egress actually reaches beyond the local machine.

        Loopback inference (list/generate: talking to OUR OWN Ollama daemon on
        127.0.0.1/localhost/::1) is not the kind of connection airplane mode is meant
        to guard against, so it is allowed through -- UNLESS ``base_url`` itself is
        not loopback, in which case this is defense in depth against a misconfigured
        or injected non-loopback client, and the call is refused like any other.

        ``clearnet=True`` call sites (pull/remove) are refused while offline
        regardless of ``base_url``: a pull instructs the separate Ollama PROCESS to
        fetch model weights over clearnet (maintainer Q9, 2026-06-16) -- egress this
        in-process socket guard cannot see. Degrade LOUDLY — never a fabricated answer.

        The ONE exemption for that clearnet half is an operator-consented EGRESS
        WINDOW (``src.ingest.egress_window``): pulling the default model IS the AI
        install the window exists for, and the operator was told, in the same breath
        as consenting, that Ollama fetches its weights itself and this app cannot
        bound which hosts it contacts. The kill switch stays engaged throughout, so
        the collector and every other gated fetch keep refusing.

        The NON-LOOPBACK ``base_url`` half is NEVER exempted by a window: that check
        is defense in depth against a misconfigured or injected client, which has
        nothing to do with installing the local AI.
        """
        from src.ingest import kill_switch_active
        from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted

        if not kill_switch_active():
            return
        if not _is_loopback_url(self.base_url):
            raise LLMUnavailable(
                "Network is OFF (airplane mode): refusing the Ollama request to a "
                "non-loopback address. Turn airplane mode off to use the local LLM."
            )
        if clearnet and not egress_permitted(PURPOSE_AI_INSTALL):
            from src.llm.install_transport import past_deadline_or

            raise LLMUnavailable(past_deadline_or(
                "Network is OFF (airplane mode): refusing the Ollama request. "
                "Turn airplane mode off to use the local LLM."
            ))

    # -- availability ------------------------------------------------------ #

    def is_available(self) -> bool:
        try:
            self.list_installed()
            return True
        except LLMUnavailable:
            return False

    def list_installed(self) -> list[str]:
        """Return installed model tags, or raise LLMUnavailable if Ollama is down."""
        self._check_kill_switch()
        try:
            resp = self._client.get("/api/tags")
            raise_for_status(resp)
        except httpx.HTTPError as exc:
            raise LLMUnavailable(
                f"Ollama not reachable at {self.shown_url}: {error_text(exc)}. Is the ollama service running?"
            ) from exc
        data = resp.json()
        # R671: a model the daemon forwards to Ollama's cloud is not "installed" here; it is never offered or counted.
        from src.llm.remote_models import is_remote_entry

        return [m["name"] for m in data.get("models", []) if not is_remote_entry(m)]

    def list_installed_detailed(self) -> list[dict]:
        """Installed models with sizes/dates as Ollama reports them (live, local).

        This is the source of truth for the in-app picker: what the operator
        ACTUALLY has, never a guessed catalog. Raises LLMUnavailable if down.
        """
        self._check_kill_switch()
        try:
            resp = self._client.get("/api/tags")
            raise_for_status(resp)
        except httpx.HTTPError as exc:
            raise LLMUnavailable(
                f"Ollama not reachable at {self.shown_url}: {error_text(exc)}. Is the ollama service running?"
            ) from exc
        from src.llm.remote_models import is_remote_entry

        out = []
        for m in resp.json().get("models", []):
            if is_remote_entry(m):
                continue  # R671: the picker never lists a model that runs off this computer
            size = m.get("size")
            out.append(
                {
                    "tag": m.get("name"),
                    "size_gb": round(size / (1024**3), 1) if isinstance(size, int) else None,
                    "modified": m.get("modified_at"),
                    # D6: the manifest digest Ollama itself reports for this tag. Read
                    # (never derived) so a pull that followed a re-pointed tag is at
                    # least VISIBLE; None when this build does not report one, which is
                    # a third state and not a match -- see weights_pin.check_pulled_digest.
                    "digest": m.get("digest") or None,
                }
            )
        return out

    # -- the local-only rule (R671) ----------------------------------------- #

    def _require_local_model(self, model: str) -> None:
        """Refuse, BEFORE any request that would run ``model``, a model the daemon would forward off this computer.

        Fail closed (``src/llm/remote_models.py`` has the rule and where in Ollama's source it was read): a cloud-suffixed name is
        refused without asking the daemon; any other name must appear in the daemon's own ``/api/tags`` with no remote field. A name
        the list does not show is "not installed" (the daemon would 404 it; asking is the same answer, earlier); a list that cannot be
        read is "not reachable". Costs one loopback ``/api/tags`` read per generation, next to a generation that takes seconds.
        """
        from src.llm.remote_models import REFUSAL, is_cloud_name, local_entry

        def refuse() -> RemoteModelRefused:
            return RemoteModelRefused(f"{REFUSAL} ({model!r})")

        if is_cloud_name(model):
            raise refuse()
        try:
            resp = self._client.get("/api/tags")
            raise_for_status(resp)
            models = (resp.json() or {}).get("models") or []
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise LLMUnavailable(
                f"Ollama not reachable at {self.shown_url}: {error_text(exc)}. Is the ollama service running?"
            ) from exc
        verdict, _entry = local_entry(model, models if isinstance(models, list) else [])
        if verdict == "cloud":
            raise refuse()
        if verdict == "missing":
            raise LLMUnavailable(f"Model {model!r} is not installed. Run: ollama pull {model}")

    # -- generation -------------------------------------------------------- #

    @measured("ollama")
    def generate(
        self,
        prompt: str,
        *,
        model: str = DEFAULT_MODEL,
        system: str | None = None,
        options: dict | None = None,
        keep_alive: str | None = None,
    ) -> GenerationResult:
        """Single-shot completion. Raises LLMUnavailable if Ollama/model is absent.

        ``keep_alive`` is passed through to Ollama verbatim (e.g. "30m", "-1" to keep
        the model loaded, "0" to unload at once). None leaves Ollama's own default.
        """
        self._check_kill_switch()
        self._require_local_model(model)
        payload: dict = {"model": model, "prompt": prompt, "stream": False}
        if system:
            payload["system"] = system
        if options:
            payload["options"] = options
        if keep_alive is not None:
            payload["keep_alive"] = keep_alive
        # Counted at the SEAM, not at the call sites: this is the only way into a
        # local model from here, so "is the AI working?" is answered structurally
        # rather than by an enumeration of the things that run models. See
        # src/llm/inflight.py.
        from src.llm.inflight import generating

        try:
            with generating(model, backend="ollama"):
                resp = self._client.post("/api/generate", json=payload)
                raise_for_status(resp)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise LLMUnavailable(
                    f"Model {model!r} is not installed. Run: ollama pull {model}"
                ) from exc
            raise LLMError(
                f"Ollama error for model {model!r}: {_http_error_text(exc)}"
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable(f"Ollama not reachable at {self.shown_url}: {error_text(exc)}") from exc
        data = resp.json()
        return GenerationResult(
            model=model,
            text=(data.get("response") or "").strip(),
            prompt_eval_count=data.get("prompt_eval_count"),
            eval_count=data.get("eval_count"),
            total_duration=data.get("total_duration"),
            load_duration=data.get("load_duration"),
            prompt_eval_duration=data.get("prompt_eval_duration"),
            eval_duration=data.get("eval_duration"),
        )

    # -- VRAM residency ----------------------------------------------------- #

    def loaded_models(self, *, strict: bool = False) -> list[dict]:
        """Models Ollama currently holds IN MEMORY, with the VRAM each is using.

        Distinct from :meth:`list_installed`, which lists what is on DISK. On a
        single-GPU machine that also runs vLLM, this is the difference between "a
        model exists" and "a model is occupying the card right now" -- and only the
        second one makes a vLLM start fail. Honest empty list when Ollama is not
        reachable: absence of a reading is not a reading of zero, and the caller is
        told which it got by :meth:`is_available`. ``strict`` raises the failure instead,
        for a caller that must tell "nothing loaded" from "no answer".
        """
        self._check_kill_switch()
        try:
            body = self._small_answer("/api/ps")
        except httpx.HTTPError:
            if strict:
                raise
            return []
        out: list[dict] = []
        for m in (json.loads(body) or {}).get("models", []) or []:
            name = m.get("name") or m.get("model")
            if not name:
                continue
            vram = m.get("size_vram")
            out.append({
                "model": name,
                "vram_bytes": vram if isinstance(vram, int) else None,
                "size_bytes": m.get("size") if isinstance(m.get("size"), int) else None,
                "context_length": m.get("context_length") if isinstance(m.get("context_length"), int) else None,
                "expires_at": m.get("expires_at") if isinstance(m.get("expires_at"), str) else None,
            })
        return out

    def _small_answer(self, path: str) -> bytes:
        """The body at ``path``, read while it arrives: one over :data:`_LIST_MAX_BYTES`, slower than :data:`_LIST_MAX_S` or packed
        (its size when unpacked is not known) is an ``httpx`` error like any other failure. The time is looked at with each piece of
        the body; the wait for the answer to begin, and for the next piece, is the client's own timeout."""
        body = bytearray()
        with self._client.stream("GET", path, headers={"Accept-Encoding": "identity"}) as resp:
            end = time.monotonic() + _LIST_MAX_S  # from here: a busy Ollama may take longer than that to begin
            raise_for_status(resp)
            if resp.headers.get("content-encoding", "identity").strip().lower() != "identity":
                raise httpx.DecodingError(f"The answer at {path} is packed, which was not asked for")
            for piece in resp.iter_bytes():
                body += piece
                if len(body) > _LIST_MAX_BYTES:
                    raise httpx.ReadError(f"The answer at {path} is larger than {_LIST_MAX_BYTES} bytes")
                if time.monotonic() > end:
                    raise httpx.ReadTimeout(f"The answer at {path} took longer than {_LIST_MAX_S:g} s")
        return bytes(body)

    def unload(self, model: str) -> bool:
        """Ask Ollama to release ``model`` from memory NOW, without stopping the daemon.

        The documented idiom: a generate call with an empty prompt and
        ``keep_alive: 0`` unloads rather than generating, so this costs no inference.
        The daemon stays up and reloads the model on its next request -- which is what
        makes this safe to do speculatively: the worst case is one model-load latency
        on the next Ollama call, never a backend that stops working.

        Returns whether Ollama accepted the request. A model that was not resident is
        not an error: the post-condition asked for is "not holding the card", and that
        already held. A model that is not plainly local is never sent (R671: the daemon would forward
        even an empty request): a cloud-suffixed name with no request at all, and a name ``/api/tags``
        lists as remote, or does not list, after that one read. Neither is resident here, so the answer
        is False.
        """
        self._check_kill_switch()
        try:
            self._require_local_model(model)
        except LLMUnavailable:
            return False
        try:
            resp = self._client.post(
                "/api/generate", json={"model": model, "prompt": "", "keep_alive": 0}
            )
            raise_for_status(resp)
        except httpx.HTTPError:
            return False
        return True

    def pull(self, model: str):
        """Pull (download + install) a model via the local Ollama process, STREAMING
        Ollama's own progress objects (yields dicts) — honest real progress, never a
        fabricated bar (invariant #20). Respects the kill switch.

        NOTE ON TRANSPORT (maintainer Q9, 2026-06-16): the pull egresses through the
        Ollama PROCESS over CLEARNET, NOT the app's Tor proxy/guarded factory — so
        airplane+Tor do not cover it. Airplane mode (the kill switch) still refuses it
        here; the UI must DISCLOSE the clearnet egress at consent.

        A cloud model is refused before the request (R671): it is a stub whose only use is to forward prompts off this computer."""
        from src.llm.remote_models import REFUSAL, is_cloud_name

        # the refusal comes first: in airplane mode "network off" would suggest going online helps, and it does not
        if is_cloud_name(model):
            raise RemoteModelRefused(f"{REFUSAL} ({model!r})")
        self._check_kill_switch(clearnet=True)
        # R763: the Ollama daemon downloads the weights itself, outside the proxy protected mode routes this app through
        from src.llm.install_transport import (
            install_watch,
            note_for,
            pull_ended,
            pull_started,
            refuse_if_protected,
        )

        pull_started()  # R765: counted before anything else, so a stop from here on names this pull
        try:
            # taken BEFORE the check, so a switch between the two still stops the pull (R765, R769); going offline too (row 1026)
            watch = install_watch()
            refuse_if_protected(LLMUnavailable)
            yield from self._pull_stream(model, watch, note_for)
        finally:
            pull_ended()

    def _pull_stream(self, model: str, watch, note_for):
        import json as _json

        reason = watch.stop_reason()
        if reason is not None:  # the switch landed after the check: no request is sent
            raise LLMUnavailable(note_for(reason))
        try:
            with self._client.stream(
                "POST", "/api/pull", json={"model": model, "stream": True}
            ) as resp:
                raise_for_status(resp)
                for line in resp.iter_lines():
                    # R765/R769: protected mode was switched on, or the settings can no longer be read. Leaving the stream closes
                    # the request, which is what stops the daemon's download; the daemon keeps no unfinished model as installed.
                    reason = watch.stop_reason()
                    if reason is not None:
                        raise LLMUnavailable(note_for(reason))
                    if not line:
                        continue
                    try:
                        prog = _json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(prog, dict):
                        live_stats.model_progress(str(prog.get("digest") or ""), prog.get("completed"), prog.get("total"))
                    yield prog
        except httpx.HTTPStatusError as exc:
            raise LLMError(f"Ollama error pulling {model!r}: {_http_error_text(exc)}") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable(f"Ollama not reachable at {self.shown_url}: {error_text(exc)}") from exc

    def remove(self, model: str) -> bool:
        """Delete an installed model via the local Ollama process. Returns True on
        success; LLMUnavailable if the model is absent. Respects the kill switch."""
        self._check_kill_switch(clearnet=True)
        try:
            resp = self._client.request("DELETE", "/api/delete", json={"model": model})
            raise_for_status(resp)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise LLMUnavailable(f"Model {model!r} is not installed.") from exc
            raise LLMError(f"Ollama error removing {model!r}: {_http_error_text(exc)}") from exc
        except httpx.HTTPError as exc:
            raise LLMUnavailable(f"Ollama not reachable at {self.shown_url}: {error_text(exc)}") from exc
        return True

    def close(self) -> None:
        self._client.close()
