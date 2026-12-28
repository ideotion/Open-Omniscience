"""Row 1248 (R1117 Part 1): the watch card's "New since the watch last fired" states its limit.

Since row 1146 "new" means added to the library after the watch last fired, so an article revised in place (a Wikipedia
page, a law, a hazard or a statistics series) is not counted as new. This states the limit where the figure is read: a hover
on the math row, in both interfaces, in all 12 languages, and in the manual. Part 2 (R1117 option C, 0.8) narrows the
limit: a kept article revised in place now counts once (tests/test_watch_revised_in_place_row1248.py), and the hover and
the manual say so.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "src" / "static" / "locales"
LABEL = "New since the watch last fired"


def _fired(**over):
    row = {"id": 7, "name": "floods", "query": "flood", "n_articles": 3, "new_articles": 1, "article_ids": [1, 2, 3]}
    row.update(over)
    return [row]


def test_the_watch_card_carries_the_hint_on_its_new_row(monkeypatch):
    from src.analytics import watches as W
    from src.briefing import producers

    monkeypatch.setattr(W, "recent_fired_watches", lambda session: _fired())
    (card,) = producers.watch_matches(None)
    rows = {r["label"]: r for r in card.trigger["math"]}
    assert rows[LABEL]["value"] == "1"
    assert rows[LABEL]["hint"] == producers.WATCH_NEW_HINT
    # Part 2 (R1117 option C): a kept article updated in place counts once, within the 500 compared
    assert "updated in place" in producers.WATCH_NEW_HINT and "each once" in producers.WATCH_NEW_HINT
    assert "Only the 500 most recently added" in producers.WATCH_NEW_HINT
    assert "Before its first firing" in producers.WATCH_NEW_HINT and "filters" in producers.WATCH_NEW_HINT and "merged backup" in producers.WATCH_NEW_HINT  # a watch with no mark counts every match as new
    # Only that row carries a hint; the others keep their two keys, so nothing else a reader of the math sees changes.
    assert all(set(r) == {"label", "value"} for lb, r in rows.items() if lb != LABEL)


def test_a_trigger_row_without_a_hint_keeps_its_shape():
    from src.briefing import producers

    trig = producers._trigger("plain", [("a", "1"), ("b", "2", "the hint")])
    assert trig["math"] == [{"label": "a", "value": "1"}, {"label": "b", "value": "2", "hint": "the hint"}]


def test_a_math_row_of_another_length_is_refused():
    import pytest

    from src.briefing import producers

    for bad in (("a",), ("a", "1", "h", "extra")):
        with pytest.raises(ValueError):
            producers._trigger("plain", [bad])


def test_the_hint_is_translated_in_every_language():
    from src.briefing import producers

    for f in sorted(LOCALES.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        assert producers.WATCH_NEW_HINT in d, f.name
        assert d[producers.WATCH_NEW_HINT].strip(), f.name
        if f.stem != "en":
            assert d[producers.WATCH_NEW_HINT] != producers.WATCH_NEW_HINT, f.name


def test_every_math_table_shows_the_hint_as_the_label_hover():
    home = (ROOT / "src" / "static" / "app-home.js").read_text(encoding="utf-8")
    assert 'r.hint ? ` title="${esc(t(r.hint))}"` : ""' in home
    simple = (ROOT / "src" / "static" / "simple" / "simple.js").read_text(encoding="utf-8")
    assert "hint=${m.hint ? tf(m.hint) : null}" in simple
    assert 'class="s-dk" title=${props.hint || null}' in simple
    analysis = (ROOT / "src" / "static" / "app-analysis.js").read_text(encoding="utf-8")
    assert 'r.hint ? ` title="${esc(t(r.hint))}"` : ""' in analysis  # the card's provenance in the analysis window
    assert ">${esc(t(r.label))}</td>" in analysis and ">${esc(r.label)}</td>" not in analysis  # its label translated too


def test_the_manual_states_the_limit():
    manual = (ROOT / "docs" / "USER_MANUAL.md").read_text(encoding="utf-8")
    i = manual.index("**Watches**")
    section = " ".join(manual[i : i + 1800].split())
    assert "updated in place since, each once" in section and "Only the 500 most recently added" in section and "every match counts as new" in section and "filters" in section and "merged backup" in section
    assert "the first check after the update only notes them" in section  # NULL never fires (R1117)
