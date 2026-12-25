"""
User-guided actor-collapse — propose → the user disposes (never silent).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Anti-amplification is **never** a transform the app performs behind the user's back
(that would make the app the arbiter §6 forbids). The model is *propose → the user
disposes*:

  * **Default = "equal but aware".** The raw equal-treatment view is the baseline; a
    coordinated cluster is *annotated on it* (see the echo-chamber card), not silently
    collapsed.
  * **The user applies a collapse**, globally or per-cluster. Only then does a
    coordinated flood fold into a single actor in any count that measures *consensus*
    (how many independent voices carry a story).
  * **Every applied collapse stays flagged and reversible.** Toggling it off reproduces
    the raw equal counts exactly. No collapse is ever applied without an explicit action.

Decisions persist as a small JSON file under the data dir (the same local-first pattern
as the briefing dismissals); an actor is identified by the stable signature of its
member set (:func:`src.integrity.actors.actor_signature`).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from src.integrity.actors import corpus_actors
from src.monitoring.secret_scrub import log_failure
from src.signals.near_dup import NEAR_DUP_METHOD, near_duplicate_clusters

_LOG = logging.getLogger(__name__)
COLLAPSE_VERSION = "oo-integrity-collapse-1"

#: Shown beside a collapse the person applied to a group found with an earlier near-identical method (see
#: :data:`src.signals.near_dup.NEAR_DUP_METHOD`). The collapse is theirs: it is kept and flagged, never undone.
EARLIER_METHOD_NOTE = (
    "This collapse was applied to a group found with the earlier, less reliable method. It is kept. Check the sources; "
    "to confirm it, expand it and apply it again."
)


def _path():
    from src.paths import data_dir

    return data_dir() / "integrity_collapse.json"


def _shape(d) -> bool:
    return isinstance(d, dict) and isinstance(d.get("applied", []), list) and all(isinstance(x, str) for x in d.get("applied", []))


def _read(*, locked: bool) -> dict[str, str | None]:
    """Each applied signature with the near-identical method its group was found with, ``None`` when the file does not say
    (it was applied before the method was recorded, so with the earlier one)."""
    from src.safety.state_file import read_json_state

    d = read_json_state(_path(), shape=_shape, locked=locked, label="integrity_collapse.json")
    if not d:
        return {}
    methods = d.get("methods")
    if not isinstance(methods, dict):
        methods = {}
    return {s: m if isinstance(m := methods.get(s), str) else None for s in d.get("applied", [])}


def _applied() -> dict[str, str | None]:
    """The applied collapses with their method, for a page that shows them. A damaged file is moved aside to a dated copy and a fresh one starts (row 1053, R1024);
    one that cannot be read just now reads as empty for this request and is left as it is."""
    from src.safety.state_file import StateFileUnavailable

    try:
        return _read(locked=False)
    except StateFileUnavailable as exc:
        log_failure(_LOG, "integrity_collapse.json could not be read just now; shown as empty and left as it is", exc, level=logging.WARNING)
        return {}


def applied_signatures() -> set[str]:
    """The signatures of the collapses the person has applied."""
    return set(_applied())


def applied_with_earlier_method() -> set[str]:
    """Those applied to a group found with another near-identical method than the one in use now."""
    return {s for s, method in _applied().items() if method != NEAR_DUP_METHOD}


def _save(sigs: dict[str, str | None]) -> None:
    """A unique temp, flushed, then moved over the file and the folder flushed (``atomic_replace``), under the file's lock (the callers):
    the fixed ``.json.tmp`` with no flush and no lock could leave a torn file after a crash or two saves at once (row 1053)."""
    from src.safety.file_lock import atomic_replace

    atomic_replace(_path(), json.dumps({
        "version": COLLAPSE_VERSION, "applied": sorted(sigs), "methods": {s: m for s, m in sorted(sigs.items()) if m},
    }, indent=2), encoding="utf-8")


def is_applied(signature: str) -> bool:
    return signature in applied_signatures()


def _change(fn) -> set[str]:
    """Read, change and write as one section under the file's lock. A file that cannot be read just now raises ``StateFileUnavailable``:
    the change is refused rather than written over it."""
    from src.safety.file_lock import file_lock

    with file_lock(_path()):
        sigs = _read(locked=True)
        fn(sigs)
        _save(sigs)
    return set(sigs)


def apply_collapse(signature: str, *, method: str | None = None) -> set[str]:
    """Apply a proposed collapse (the user's explicit action). ``method`` is the near-identical method the proposal named:
    a page left open since before the update names none, and its group is then marked as found with the earlier one."""
    return _change(lambda sigs: sigs.update({signature: method if method == NEAR_DUP_METHOD else None}))


def revert_collapse(signature: str) -> set[str]:
    """Undo an applied collapse — the raw equal view returns for that cluster."""
    return _change(lambda sigs: sigs.pop(signature, None))


def apply_all(session, **kwargs) -> set[str]:
    """Apply every currently-proposed actor (the 'collapse globally' action)."""
    result = corpus_actors(session, **kwargs)
    return _change(lambda sigs: sigs.update({actor.signature: NEAR_DUP_METHOD for actor in result.actors}))


def revert_all() -> set[str]:
    """Undo every applied collapse. Read first all the same: a damaged file is moved aside before the empty set is written, never written over."""
    return _change(lambda sigs: sigs.clear())


def collapse_status(session, **kwargs) -> dict:
    """The proposed actors annotated with whether the user has applied each."""
    from src.integrity.actors import actor_view

    result = corpus_actors(session, **kwargs)
    applied = _applied()
    earlier = {s for s, m in applied.items() if m != NEAR_DUP_METHOD}
    actors = actor_view(result)
    for a in actors:
        a["applied"] = a["signature"] in applied
        a["applied_earlier_method"] = a["signature"] in earlier
    return {
        "method": result.method,
        "caveat": result.caveat,
        "n_documents": result.n_documents,
        "n_sources": result.n_sources,
        "applied_count": sum(1 for a in actors if a["applied"]),
        # Kept from the earlier method and matching no group found now: they change nothing until one matches again.
        "applied_earlier_unmatched": len(earlier - {a["signature"] for a in actors}),
        "earlier_method_note": EARLIER_METHOD_NOTE,
        "near_identical_method": NEAR_DUP_METHOD,  # sent back with an apply
        "actors": actors,
    }


def story_prominence(
    session,
    *,
    days: int = 14,
    threshold: float = 0.6,
    min_chars: int = 200,
    limit: int = 2000,
    weight_by_novelty: bool = False,
) -> dict:
    """How many **independent voices** carry each story — raw vs actor-collapsed.

    A *story* is a near-duplicate cluster of recent articles (singletons included). Its
    prominence is the number of distinct sources covering it. When the user has applied
    a collapse, every member source of an applied actor counts as **one** voice for that
    story — so a 40-puppet flood reads as 1 voice, not 40, and a genuine single-source
    story is no longer drowned. With nothing applied, ``voices_collapsed == voices_raw``
    (the equal view, exactly).

    ``weight_by_novelty`` (opt-in, off by default — anti-amplification is user-guided,
    never silent) adds, per story, the **novelty** of its earliest article against the
    corpus in time order: a story that merely re-tells earlier-seen text scores low even
    if it sits just under the near-dup threshold, and ``novelty_weighted_voices`` scales
    the collapsed voice count by that novelty. The equal view is reproduced exactly by
    leaving this off.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func

    from src.database.models import Article, Source

    cutoff = datetime.now(UTC) - timedelta(days=days)
    rows = (
        session.query(Article.id, Source.name, Source.domain, Article.title, Article.content, Article.source_id)
        .outerjoin(Source, Source.id == Article.source_id)
        .filter(func.coalesce(Article.published_at, Article.created_at) >= cutoff)
        .order_by(Article.id.desc())
        .limit(limit)
        .all()
    )
    from src.database.outlet import OutletMap

    outlets = OutletMap(session)  # a story's voices are OUTLETS: one site's several feeds are one voice
    source_of: dict[str, str] = {}
    texts: dict[str, str] = {}
    title_of: dict[str, str] = {}
    for aid, name, domain, title, content, src_id in rows:
        sid = str(aid)
        text = content or title or ""
        if len(text) < min_chars:
            continue
        source_of[sid] = outlets.label(src_id, name, domain)
        texts[sid] = text
        title_of[sid] = title or "(untitled)"

    nd = near_duplicate_clusters(texts, threshold=threshold)
    clustered: set[str] = set()
    stories: list[set[str]] = []
    for cluster in nd.clusters:
        members = set(cluster.members)
        stories.append(members)
        clustered |= members
    # Singletons (a story told by one piece) are stories too.
    for sid in texts:
        if sid not in clustered:
            stories.append({sid})

    applied = applied_signatures()
    applied_member_sets: list[set[str]] = []
    if applied:
        for actor in corpus_actors(
            session, days=days, threshold=threshold, min_chars=min_chars, limit=limit
        ).actors:
            if actor.signature in applied:
                applied_member_sets.append(set(actor.sources))

    def _collapsed_voices(srcs: set[str]) -> int:
        if not applied_member_sets:
            return len(srcs)
        remaining = set(srcs)
        voices = 0
        for members in applied_member_sets:
            if remaining & members:
                voices += 1  # the whole actor = one voice
                remaining -= members
        return voices + len(remaining)

    # Optional novelty per story (opt-in): process stories oldest-first (the earliest
    # member id approximates the earliest sighting) so an original scores ~1 and a
    # late near-echo scores low — the §6 "information contributed" weighting.
    novelty_of: dict[str, float] = {}
    if weight_by_novelty:
        from src.signals.novelty import NoveltyIndex

        index = NoveltyIndex()
        ordered_stories = sorted(stories, key=lambda m: min(int(x) for x in m))
        for members in ordered_stories:
            rep = min(members, key=int)
            r = index.measure_and_add(texts[rep])
            novelty_of[rep] = 1.0 if r.ratio is None else round(r.ratio, 3)

    out = []
    for members in stories:
        srcs = {source_of[m] for m in members}
        # The representative is the earliest (lowest-id) member — and it MUST be computed
        # with the same key used to populate novelty_of above (F-002: a string sort here
        # vs an int sort there mis-keyed the lookup, defaulting novelty to 1.0).
        rep = min(members, key=int)
        item: dict[str, Any] = {
            "representative": rep,
            "title": title_of[rep],
            "articles": len(members),
            "voices_raw": len(srcs),
            "voices_collapsed": _collapsed_voices(srcs),
            "sources": sorted(srcs),
        }
        if weight_by_novelty:
            nov = novelty_of.get(rep, 1.0)
            item["novelty"] = nov
            item["novelty_weighted_voices"] = round(item["voices_collapsed"] * nov, 3)
        out.append(item)
    if weight_by_novelty:
        out.sort(
            key=lambda s: (-s["novelty_weighted_voices"], -s["voices_collapsed"], -s["articles"])
        )
    else:
        out.sort(key=lambda s: (-s["voices_collapsed"], -s["voices_raw"], -s["articles"]))
    return {"applied": bool(applied), "weighted_by_novelty": weight_by_novelty, "stories": out}


# Back-compat alias for the package export.
actor_weighted_source_counts = story_prominence
