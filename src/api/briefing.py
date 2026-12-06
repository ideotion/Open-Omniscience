"""
Briefing API: the Home triage feed, dismissals, and the draft accumulator.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``GET /api/briefing`` serves the cached card feed (instant Home); ``refresh``
recomputes it from the registered producers. Dismissals and the newsletter draft are
single-user JSON state under the data dir. Every card already carries its method,
caveat and evidence — this router only moves them; it never computes a verdict.
"""

from __future__ import annotations

import copy
import itertools
import secrets
import threading

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.analytics.equivalence import _norm
from src.briefing import draft as draft_store
from src.briefing import service
from src.database.session import get_db
from src.monitoring.secret_scrub import http_detail

router = APIRouter(prefix="/api/briefing", tags=["briefing"])


class CardRef(BaseModel):
    id: str


class DraftAdd(BaseModel):
    card: dict
    note: str = ""


class NoteUpdate(BaseModel):
    id: str
    note: str = ""


class TitleUpdate(BaseModel):
    title: str


def _annotate_card_terms(payload: dict, db: Session, target_lang: str | None) -> dict:
    """Fill each keyword card's ``term_translation`` / ``term_lang`` for ONE reader.

    Q411 = a is a RULED EXCEPTION to the "data never translates" design note at
    ``i18n.js:162``: the keyword term normally travels as data precisely because a term
    must not be translated by the i18n walker, and this says that for the card TITLE it
    should be — through the template, not through the walker. So the template stays a
    fixed keyable frame and the translation arrives as another DATA var beside the term.

    WORKS ON A COPY. ``get_briefing`` serves a cached structure, and annotating it in
    place would stamp one reader's language onto everybody's — the defect
    ``_annotate_after_cache`` carries its own warning about. No copy at all when there is
    nothing to annotate, so the no-``target_lang`` path stays byte-identical.

    A card whose term has no translation keeps ``term_translation`` ABSENT, and the
    client then renders the untranslated template. Filling it with the term itself would
    make every card read "“Wahl” (translated from German: Wahl)".
    """
    tl = (target_lang or "").strip().casefold()
    if not tl or not isinstance(payload, dict):
        return payload
    from src.analytics.equivalence import resolve_translation
    from src.analytics.translation_store import tentative_translations

    cards = _keyword_cards(payload)
    if not cards:
        return payload
    terms = [str(c["title_vars"]["term"]) for c in cards]
    langs = _term_languages(db, terms)
    try:
        tent = tentative_translations(db, terms, tl)
    except Exception:  # noqa: BLE001 - a pre-migration store: the ladder reports untranslated
        tent = {}
    out = copy.deepcopy(payload)
    for card in _keyword_cards(out):
        term = str(card["title_vars"]["term"])
        key = _norm(term)
        src = langs.get(key)
        res = resolve_translation(src, key, tl, tentative=tent.get(key))
        if src:
            card["title_vars"]["term_lang"] = src
        card["translation_tier"] = res.tier
        if res.text:
            card["title_vars"]["term_translation"] = res.text
            card["title_i18n"] = _TRANSLATED_TITLE
    return out


def _keyword_cards(payload: dict) -> list[dict]:
    """Every distinct card carrying a keyword term, from ``cards`` AND ``buckets``.

    ``_present`` serves ``cards`` as a flat LIST and ``buckets`` as
    ``[{"bucket", "label", "cards": [...]}]`` over the SAME dicts. This read
    ``cards`` as a dict of buckets from 2026-09-17, so ``.values()`` raised on every
    non-empty briefing and Home showed its error state for every language. Both are
    walked because a client may render either; deduped by identity so a card shared
    between them (``deepcopy`` keeps that sharing) is annotated once.
    """
    lists: list = [payload.get("cards")]
    for bucket in payload.get("buckets") or []:
        if isinstance(bucket, dict):
            lists.append(bucket.get("cards"))
    seen: set[int] = set()
    found: list[dict] = []
    for cards in lists:
        if not isinstance(cards, list):
            continue
        for c in cards:
            if (
                isinstance(c, dict) and id(c) not in seen
                and isinstance(c.get("title_vars"), dict) and c["title_vars"].get("term")
            ):
                seen.add(id(c))
                found.append(c)
    return found


#: Q411 = a's template, VERBATIM from the ruling. Swapped in for a card whose term was
#: actually translated; a card without a translation keeps the producer's own template,
#: because a frame with an unfilled hole renders a literal ``{term_translation}``.
_TRANSLATED_TITLE = '“{term_translation}” (translated from {term_lang}: {term})'


def _term_languages(db: Session, terms: list[str]) -> dict[str, str]:
    """``{normalised term: language}`` from the keyword index, for the cards on screen.

    Reads ``Keyword.language``, which Q414 = a demoted to a CACHE of the per-mention
    majority that ``reconcile_keyword_language`` maintains. Good enough here and stated
    as such: a card title is a display surface, the ladder refuses rather than guesses
    when the language is absent, and an unknown language simply leaves the card
    untranslated rather than translating it from a language nobody measured.
    """
    from src.database.models import Keyword

    keys = [k for k in {_norm(t) for t in terms} if k]
    if not keys:
        return {}
    rows = db.query(Keyword.normalized_term, Keyword.language).filter(
        Keyword.normalized_term.in_(keys), Keyword.language.isnot(None)
    ).all()
    return {k: v for k, v in rows if v}


# --- the conditional poll (row 792) ------------------------------------------------------------------------------- #
#
# Home asks for this feed every 15 s and got the whole body each time (56 KB measured on a small store), built again
# from the cache file, an article count, a min/max of the dates and the per-reader title queries. The answer now carries
# an ``ETag``, and a poll that sends it back in ``If-None-Match`` is answered ``304`` with no body while nothing the body
# is made of has moved.
#
# The tag is an opaque name for a STATE, never a hash of the body (hashing would mean building the body). The state is
# everything the body is read from: the corpus generation ``insights._ids_memo_generation`` keeps (SQLite's
# ``data_version`` on the pinned probe connection, the write gate's grants, the served-cache invalidation count, the
# probe's identity, the loaded concept rings), the cache file's identity (inode, mtime, size), the dismissed ids, the
# two request arguments, and the refresh state the view carries. Each part is read BEFORE the body is built, so a
# change that lands in between gives the body a tag that is already out of date and the next poll gets a full answer:
# the error is one extra body, never a kept stale one.
#
# No tag, and so no 304, when: ``force`` is set; the generation cannot be read (not SQLite, or a pool whose one
# connection is the database); the cache file's identity cannot be read. Limits, stated: the tags live in this process
# (after a restart the first poll gets a full body); a cache file rewritten in place with the same size inside one
# mtime tick of the file system would not be seen (the app replaces the file, which changes its inode); while a
# collection pass commits, the generation moves and every poll is a full answer, as before.
#
# The 304 path still does what a poll does besides answering: ``service.poll_unchanged_status`` judges staleness and
# starts the background refresh a stale feed is owed.
_TAG_LOCK = threading.Lock()
_TAG_NONCE = secrets.token_hex(6)  # so a tag of an earlier process never matches one of this process
_TAG_SERIAL = itertools.count(1)
_TAG_MAX = 32  # (include_dismissed, language) variants remembered: 12 languages x 2
#: variant -> (state before the body, refresh state, tag)
_TAGS: dict[tuple, tuple] = {}

_STATUS_KEYS = ("refreshing", "progress", "paused")


def _file_identity(path) -> tuple | None:
    """What tells one written file from the next without reading it; ``("absent",)`` when there is none."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return ("absent",)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _poll_state(db: Session, include_dismissed: bool, target_lang: str | None) -> tuple[object, tuple, tuple] | None:
    """``(generation, variant, state)`` for this request, or ``None`` when a part cannot be read (then no tag)."""
    try:
        from src.api.insights import _ids_memo_generation

        generation = _ids_memo_generation(db.get_bind())
        cache = _file_identity(service._cache_path())
        if generation is None or cache is None:
            return None
        variant = (bool(include_dismissed), (target_lang or "").strip().casefold())
        return generation, variant, (generation, cache, frozenset(service.dismissed_ids()))
    except Exception:  # noqa: BLE001 - the conditional path is an economy: any doubt means a full answer
        return None


def _status_of(view: dict) -> dict:
    return {k: view[k] for k in _STATUS_KEYS if k in view}


def _sent_tags(if_none_match: str | None) -> set[str]:
    out = set()
    for part in (if_none_match or "").split(","):
        part = part.strip()
        out.add(part[2:] if part.startswith("W/") else part)
    return out


@router.get("")
def get_briefing(
    response: Response,
    force: bool = False,
    include_dismissed: bool = False,
    target_lang: str | None = Query(None, description="UI language for keyword translations"),
    if_none_match: str | None = Header(None),
    db: Session = Depends(get_db),
):
    """The cached briefing feed, grouped by bucket. Recompute (when stale/absent or
    forced) runs OFF the request thread — the request never blocks; the response
    carries a ``refreshing`` flag + progress while a background recompute runs.

    ``target_lang`` is Q411 = a's seam, and it is read HERE rather than in the producer
    for a reason worth stating: a card is built once by a BACKGROUND refresh that has no
    reader and therefore no locale, and the only server-side candidate —
    ``settings.default_language`` — is declared and used by nothing in the tree (checked,
    2026-09-17). Translating a card at produce time would mean picking a language for
    everyone, so an Arabic reader would be served a French translation of a German term,
    which is worse than showing them the term. Annotating at SERVE time is the shape this
    API already uses for exactly this problem (``insights._annotate_after_cache``): the
    cache stays language-neutral and each reader gets their own answer.
    """
    polled = None if force else _poll_state(db, include_dismissed, target_lang)
    generation = polled[0] if polled else None
    if polled and if_none_match:
        _gen, variant, state = polled
        with _TAG_LOCK:
            known = _TAGS.get(variant)
        # Nothing the body is read from has moved: the poll's own work (a stale feed starts its refresh) still runs, and
        # the refresh state it leaves must be the one already served.
        if (
            known is not None and known[0] == state and known[2] in _sent_tags(if_none_match)
            and service.poll_unchanged_status(db, generation=generation) == known[1]
        ):
            return Response(status_code=304, headers={"ETag": known[2], "Cache-Control": "no-store"})
    out = service.get_briefing(
        db, force=force, include_dismissed=include_dismissed, background=True, generation=generation
    )
    out = _annotate_card_terms(out, db, target_lang)
    # ``no-store``: the tag must not make a browser keep the cards in its own cache on disk; the page holds the copy a
    # 304 stands for (``api()``'s ``conditional`` option), in memory.
    response.headers["Cache-Control"] = "no-store"
    if polled:
        _gen, variant, state = polled
        status = _status_of(out)
        with _TAG_LOCK:
            known = _TAGS.get(variant)
            if known is not None and known[0] == state and known[1] == status:
                tag = known[2]
            else:
                tag = f'"{_TAG_NONCE}-{next(_TAG_SERIAL)}"'
                if variant not in _TAGS and len(_TAGS) >= _TAG_MAX:
                    _TAGS.clear()
                _TAGS[variant] = (state, status, tag)
        response.headers["ETag"] = tag
    return out


@router.post("/refresh")
def refresh_briefing(db: Session = Depends(get_db)) -> dict:
    """Kick a background recompute (also done automatically after each scrape) and
    return the current feed immediately with a ``refreshing`` flag — never blocks."""
    return service.get_briefing(db, force=True, background=True)


@router.post("/dismiss")
def dismiss_card(ref: CardRef) -> dict:
    """Hide a card from the feed (reversible — it can be restored)."""
    if not ref.id:
        raise HTTPException(status_code=400, detail="id is required")
    ids = service.dismiss(ref.id)
    return {"dismissed": sorted(ids)}


@router.post("/restore")
def restore_card(ref: CardRef) -> dict:
    """Un-dismiss a previously dismissed card."""
    ids = service.restore(ref.id)
    return {"dismissed": sorted(ids)}


@router.post("/dismissed/clear")
def clear_dismissed() -> dict:
    """Restore every dismissed card."""
    service.clear_dismissed()
    return {"dismissed": []}


# --- draft accumulator ----------------------------------------------------- #


@router.get("/draft")
def get_draft() -> dict:
    """The current newsletter draft (pinned cards + notes)."""
    return draft_store.load_draft()


@router.post("/draft/add")
def draft_add(body: DraftAdd) -> dict:
    """Pin a card into the draft."""
    try:
        return draft_store.add_card(body.card, note=body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc


@router.delete("/draft/{card_id}")
def draft_remove(card_id: str) -> dict:
    """Remove a pinned card from the draft."""
    return draft_store.remove_card(card_id)


@router.put("/draft/note")
def draft_note(body: NoteUpdate) -> dict:
    """Set the user's note on a pinned card."""
    return draft_store.set_note(body.id, body.note)


@router.put("/draft/title")
def draft_title(body: TitleUpdate) -> dict:
    """Rename the draft (the exported issue's title)."""
    return draft_store.set_title(body.title)


@router.post("/draft/clear")
def draft_clear() -> dict:
    """Empty the draft."""
    return draft_store.clear_draft()


@router.get("/draft/export.md", response_class=PlainTextResponse)
def draft_export() -> str:
    """Export the draft as evidence-carrying Markdown."""
    return draft_store.export_markdown()
