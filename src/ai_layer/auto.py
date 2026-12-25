"""Auto-on-ingest: run the user's ENABLED, ``run_on_ingest`` custom extractors over recent
articles, OFF the scrape hot path.

Wired into the scheduler's post-pass housekeeping — NEVER inline at ingest, because a local
model in the scrape loop would stall collection (seconds per article). Opt-in by
construction: with no auto prompts (the default) this is a single empty query, so the cost
is zero until the user flips a prompt's "run automatically on new articles" toggle.
``skip_existing`` means only NEW articles cost a model call; already-processed ones are a
cheap DB skip, so the backlog drains over passes without re-paying. Results are
``ai_keyword`` rows of each prompt's ``output_kind`` (the unified, labelled-unreliable AI
lens) — NEVER the trusted keyword index.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import LargeBinary, cast, select
from sqlalchemy.orm import Session

from src.ai_layer.jobs import ArticleWork, extract_for_articles
from src.database.models import AiCustomPrompt, Article
from src.llm.ollama import DEFAULT_MODEL, OllamaClient
from src.monitoring.secret_scrub import log_failure

if TYPE_CHECKING:
    from src.llm.backend import LlmBackend

logger = logging.getLogger(__name__)

#: Recent articles scanned per pass. ``skip_existing`` drains any backlog over passes, so a
#: bound here just caps per-pass LLM work — new articles beyond it are picked up next pass.
AUTO_LIMIT = 50


def _active_model() -> str:
    """The operator's chosen model (stored UI setting) else the built-in default — resolved
    here so the scheduler never has to import the API layer. Never fatal."""
    try:
        from src.config.app_settings import load_settings

        return load_settings().llm_model or DEFAULT_MODEL
    except Exception:  # noqa: BLE001 - a settings hiccup must not break a scrape
        return DEFAULT_MODEL


class DuePrompt(NamedTuple):
    id: int
    label: str
    output_kind: str
    prompt_text: str


def due_auto_prompts(session: Session) -> list[DuePrompt]:
    """The custom extractors that are BOTH enabled and flagged to run on new articles. The text columns are read as bytes, so a row
    that holds no text is passed over and the others run (row 1512)."""
    p = AiCustomPrompt
    rows = session.execute(
        select(p.id, *(cast(c, LargeBinary) for c in (p.label, p.output_kind, p.prompt_text)))
        .where(p.enabled.is_(True), p.run_on_ingest.is_(True)).order_by(p.id)
    ).all()
    due = []
    for pid, *raw in rows:
        try:
            due.append(DuePrompt(pid, *(bytes(v or b"").decode("utf-8") for v in raw)))
        except UnicodeDecodeError:
            logger.warning("auto-on-ingest: prompt %s holds no readable text and is passed over", pid)
    return due


def _recent_work(session: Session, limit: int) -> list[ArticleWork]:
    """The most recent articles as plain snapshots (the job never holds the ORM session)."""
    rows = session.execute(
        select(Article.id, Article.title, Article.content, Article.language)
        .order_by(Article.id.desc())
        .limit(limit)
    ).all()
    return [ArticleWork(r[0], r[1] or "", r[2] or "", r[3]) for r in rows]


def run_auto_on_ingest(
    session: Session,
    client: OllamaClient | LlmBackend | None = None,
    *,
    model: str | None = None,
    limit: int = AUTO_LIMIT,
) -> dict:
    """Run every DUE (enabled + ``run_on_ingest``) custom extractor over the most recent
    ``limit`` articles. Best-effort + bounded; never raises.

    Returns a tally ``{prompts, ran, stored, skipped, failed}``. ``ran`` is ``False`` when
    there are no auto prompts (the default) or the local model is unavailable — in the
    latter case we do nothing rather than spam failed events. One prompt failing never
    stops the others.

    When no explicit ``client`` is supplied, resolves through the dual-backend seam
    (``src.llm.backend.get_client_with_name`` -- vLLM on a GPU machine, Ollama otherwise,
    RULED A12) instead of hardcoding Ollama, mirroring ``src.law.summarize.advance_law_summaries``
    -- the exact same scheduler-ride-along role. A bare ``OllamaClient()`` default here meant
    this specific auto-on-ingest lane silently never fired on a vLLM-only host (no Ollama
    installed): ``OllamaClient.is_available()`` would deterministically return ``False`` even
    though a working vLLM client was reachable."""
    # PREEMPTION (2026-08-01 ruling 13): the SAME exclusive hold every other
    # background-AI entry point checks. A user's own batch owns the model; these
    # extractors are unattended work and can wait for the next pass.
    from src.ai_layer.coordinator import user_batch_active

    _hold = user_batch_active()
    if _hold["held"]:
        return {"prompts": 0, "ran": False, "stored": 0, "skipped": 0, "failed": 0,
                "held_by": _hold["holders"]}

    out: dict = {"prompts": 0, "ran": False, "stored": 0, "skipped": 0, "failed": 0}
    try:
        prompts = due_auto_prompts(session)
    except Exception as exc:  # noqa: BLE001
        log_failure(logger, "auto-on-ingest: could not list prompts", exc, level=logging.WARNING)
        return out
    out["prompts"] = len(prompts)
    if not prompts:
        return out
    if client is None:
        from src.llm.backend import get_client_with_name

        _, client = get_client_with_name()
    try:
        if not client.is_available():
            return out  # local model down -> no-op (never a wall of failed events)
    except Exception:  # noqa: BLE001
        return out
    work = _recent_work(session, limit)
    if not work:
        return out
    mdl = model or _active_model()
    out["ran"] = True
    for p in prompts:
        try:
            for event in extract_for_articles(
                work,
                client,
                model=mdl,
                kind=p.output_kind,
                system=p.prompt_text,
                prompt_version=f"custom:{p.id}",
                skip_existing=True,
            ):
                if event.get("event") == "item":
                    st = event.get("status")
                    if st in ("stored", "skipped", "failed"):
                        out[st] += 1
        except Exception as exc:  # noqa: BLE001 - one bad prompt never breaks the others
            log_failure(logger, f"auto-on-ingest: prompt {p.id} failed", exc, level=logging.WARNING)
    return out
