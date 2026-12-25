"""What the diagnostics say of a card that carries words the person typed (row 1234, R1110).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A fired watch's card names the watch and quotes its query, the alert banner lists it by name, and a rising theme's card names a theme the person may have made. Home shows
them; a diagnostics file is made to be sent to someone, so there the same card says that they were left out, and keeps every count.
"""
from __future__ import annotations

import copy
from dataclasses import is_dataclass, replace
from typing import Any

#: The card types whose text holds what the person typed, by the signal fields and frame variables that carry it.
TYPED_CARDS: dict[str, frozenset[str]] = {"watch_match": frozenset({"name", "query"})}
#: The alert banner's card, which lists the fired watches by name among its evidence, each behind these words.
ALERT_CARD, WATCH_EVIDENCE, WATCH_EVIDENCE_URL = "severity_alert", "Watch: ", "/#home"

NAME_LEFT_OUT = "(name left out)"
QUERY_LEFT_OUT = "(search text left out)"
MEMBER_LEFT_OUT = "(member left out)"
_SAID = {"name": NAME_LEFT_OUT, "query": QUERY_LEFT_OUT, "driver": MEMBER_LEFT_OUT, "driven_by": MEMBER_LEFT_OUT}
#: The title of such a card when it carries no frames to write it from (an older Home cache).
TITLE_LEFT_OUT = f"Watch {NAME_LEFT_OUT} matched"
SUMMARY_LEFT_OUT = "The watch's name and search text are left out of this file."
#: What the files made to be sent still name, said beside their buttons (a locale key, the same words) and in their manifests.
FILES_STILL_NAME = (
    "These files name the sources, Wikipedia pages and laws you follow. They can also hold other names and notes you typed, such "
    "as a file name, a tag or a market rule. Check them before you share them."
)
#: The rising-theme card. A theme the app ships keeps its name; the person's own, and a member they added, are left out.
THEME_CARD = "supergroup_rising"
THEME_TITLE_LEFT_OUT = f"A theme {NAME_LEFT_OUT} is rising"
THEME_SUMMARY_LEFT_OUT = "This card's summary names a theme or a member the person added, so it is left out of this file."
_THEME_TITLE = ("“", "” is rising in your corpus")   # around the theme's name in the card's title


def _names_a_watch(item: Any) -> bool:
    return isinstance(item, dict) and item.get("url") == WATCH_EVIDENCE_URL and str(item.get("title") or "").startswith(WATCH_EVIDENCE)


def _said(values: dict | None, typed: frozenset[str]) -> dict | None:
    if not isinstance(values, dict):
        return values
    return {k: _SAID[k] if k in typed else v for k, v in values.items()}


def theme_for_a_file(name: str, members: list[str]) -> dict:
    """A theme as a file made to be sent carries it: the names the app ships, and how many of the person's own were left out."""
    from src.analytics.supergroup_seed import shipped_themes

    shipped = shipped_themes().get(name)
    kept = sorted(m for m in members if m in (shipped or ()))
    return {"name": name if shipped is not None else NAME_LEFT_OUT, "members": kept, "members_left_out": len(members) - len(kept)}


def merges_for_a_file(overrides: dict[str, dict]) -> dict[str, dict]:
    """The merges and splits the person made, as a file made to be sent carries them (row 1371): which keywords belong together and
    how many groups there are, and not the name typed for a group, nor the key made from it. A group whose name is one of its own
    keywords keeps it. What is stored is not changed, and two groups stay two groups."""
    members: dict[str, set[str]] = {}
    for term, held in overrides.items():
        members.setdefault(str(held.get("family_key")), set()).add(term)
    out: dict[str, dict] = {}
    said: dict[str, str] = {}
    for n, (key, terms) in enumerate(sorted(members.items()), 1):
        said[key] = key if key in terms or key.startswith("__alone__:") else f"(merged keywords {n}, name left out)"
    for term, held in overrides.items():
        key = str(held.get("family_key"))
        label = held.get("label")
        own = isinstance(label, str) and " ".join(label.split()).casefold() in members[key]
        out[term] = {**held, "family_key": said[key],
                     "label": label if own or label is None else said[key] if said[key] != key else NAME_LEFT_OUT}
    return out


def _typed_in_theme(get) -> frozenset[str]:
    """Which words of a rising theme's card are the person's own. A card whose theme's name can be read neither from its frames nor
    from its title is treated as one of theirs."""
    from src.analytics.supergroup_seed import shipped_themes

    frames = get("i18n") if isinstance(get("i18n"), dict) else {}
    named = [fr["v"].get("name") for field in frames.values() if isinstance(field, list) for fr in field
             if isinstance(fr, dict) and isinstance(fr.get("v"), dict) and "name" in fr["v"]]
    title = str(get("title") or "")
    if not named and title.startswith(_THEME_TITLE[0]) and title.endswith(_THEME_TITLE[1]):   # a row kept without its frames
        named = [title.removeprefix(_THEME_TITLE[0]).removesuffix(_THEME_TITLE[1])]
    shipped = shipped_themes().get(str(named[0])) if named else None
    if shipped is None:
        return frozenset({"name", "driver", "driven_by"})
    driver = _driver(get)
    if driver is None:   # named in the trigger's row alone, it cannot be told whose it is
        trigger = get("trigger")
        said = isinstance(trigger, dict) and trigger != _trigger_without(trigger)
        return frozenset({"driver", "driven_by"}) if said else frozenset()
    return frozenset() if driver in shipped else frozenset({"driver", "driven_by"})


def _driver(get) -> str | None:
    """The member a rising theme's card names, from its signal, else from its frames."""
    signal = get("signal")
    driver = signal.get("driven_by") if isinstance(signal, dict) else None
    if driver is None:
        frames = get("i18n") if isinstance(get("i18n"), dict) else {}
        driver = next((fr["v"]["driver"] for field in frames.values() if isinstance(field, list) for fr in field
                       if isinstance(fr, dict) and isinstance(fr.get("v"), dict) and "driver" in fr["v"]), None)
    return None if driver is None else str(driver)


def _composed(frames: dict, field: str, instead: str) -> str:
    """A field's sentence from its frames, or ``instead`` when it has none that can be read."""
    from src.briefing.card import frames_text

    held = frames.get(field)
    if not isinstance(held, list) or not held or not all(isinstance(fr, dict) and isinstance(fr.get("t"), str) for fr in held):
        return instead
    return frames_text(held)


def _trigger_without(trigger: Any) -> Any:
    if not isinstance(trigger, dict) or not isinstance(trigger.get("math"), list):
        return trigger
    return {**trigger, "math": [{**r, "value": MEMBER_LEFT_OUT} if isinstance(r, dict) and r.get("label") == "Driven by" else r
                                for r in trigger["math"]]}


def _parts(kind: Any, get) -> dict | None:
    """The fields to replace on a card of type ``kind``, or None when it carries nothing typed."""
    if kind == ALERT_CARD:
        listed = get("evidence")
        if not isinstance(listed, list) or not any(_names_a_watch(e) for e in listed):
            return None
        return {"evidence": [{**e, "title": f"{WATCH_EVIDENCE}{NAME_LEFT_OUT}"} if _names_a_watch(e) else e for e in listed]}
    typed = _typed_in_theme(get) if kind == THEME_CARD else TYPED_CARDS.get(kind) if isinstance(kind, str) else None
    if not typed:
        return None
    title, summary = (THEME_TITLE_LEFT_OUT, THEME_SUMMARY_LEFT_OUT) if kind == THEME_CARD else (TITLE_LEFT_OUT, SUMMARY_LEFT_OUT)
    if kind == THEME_CARD and "name" not in typed:   # a theme the app ships, driven by a member the person added
        title = str(get("title") or title)
    frames = copy.deepcopy(get("i18n")) if isinstance(get("i18n"), dict) else {}
    for field in frames.values():
        for fr in field if isinstance(field, list) else ():
            if isinstance(fr, dict) and isinstance(fr.get("v"), dict):
                fr["v"] = _said(fr["v"], typed)
    return {
        "i18n": frames,
        "title": _composed(frames, "title", title),
        "summary": _composed(frames, "summary", summary),
        "title_vars": _said(get("title_vars"), typed),
        "signal": _said(get("signal"), typed),
        "trigger": _trigger_without(get("trigger")) if kind == THEME_CARD else get("trigger"),
    }


def without_typed_text(card: Any) -> Any:
    """``card`` (a Card, a Home-cache dict, or an object with the same attributes) with the person's own words left out and every
    count kept; the same object back when its type carries none. Never changes the card it is given."""
    if isinstance(card, dict):
        parts = _parts(card.get("type"), card.get)
        return card if parts is None else {**card, **{k: v for k, v in parts.items() if k in card}}
    held = vars(card)
    parts = _parts(held.get("type"), held.get)
    if parts is None:
        return card
    if is_dataclass(card) and not isinstance(card, type):
        return replace(card, **parts)
    out = copy.copy(card)
    vars(out).update({k: v for k, v in parts.items() if k in held})
    return out


def edition_without_typed_text(edition: dict) -> dict:
    """A Bulletin edition as a diagnostics file may read it: its cards section through ``section_without_typed_text``."""
    sections = edition.get("sections")
    if not isinstance(sections, list):
        return edition
    return {**edition, "sections": [section_without_typed_text(s) if isinstance(s, dict) and s.get("section") == "cards" else s for s in sections]}


def plan_without_typed_text(plan: Any) -> Any:
    """A restore plan as a report made to be sent may carry it: every count, and per table how many differences it named, never the
    differences themselves (a watch's are its name and its two queries)."""
    if not isinstance(plan, dict):
        return plan
    return {k: {**v, "conflicts": [], "conflicts_left_out": len(v["conflicts"])}
            if isinstance(v, dict) and isinstance(v.get("conflicts"), list) and v["conflicts"] else v for k, v in plan.items()}


def section_without_typed_text(section: Any) -> Any:
    """The Bulletin's cards section (``src/bulletin/cards.py``) as a diagnostics file may carry it: the rows of a fired watch lose
    its name and query, in their composed lines too. The user's own Bulletin never passes here."""
    if not isinstance(section, dict) or not isinstance(section.get("types"), list):
        return section
    from src.bulletin.cards import _signal_line, _signal_pairs

    def row(kind: Any, held: dict) -> dict:
        said = without_typed_text({**held, "type": kind})
        if said.get("signal") != held.get("signal"):
            said = {**said, "signal_line": _signal_line(said["signal"]), "signal_pairs": _signal_pairs(said["signal"])}
        return {k: v for k, v in said.items() if k in held}

    types = [{**t, "cards": [row(t.get("type"), c) for c in t.get("cards") or []]} for t in section["types"]]
    return {**section, "types": types}
