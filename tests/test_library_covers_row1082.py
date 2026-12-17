"""Row 1082 (R1046): every diagnostics file built from the articles that is not refused when the library is split says,
in the file itself, what it covers (``library_covers``): the whole library, or the main part only."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.analytics import split_gate

_ROOT = Path(__file__).resolve().parents[1]

#: The files Plan's 12-16 note and the row 1090 security reads named, by the module that writes the field.
_PRODUCERS = {
    "field cards": "src/api/diagnostics/field_cards.py",
    "source quality (zip manifest)": "src/analytics/source_quality.py",
    "card audit (report and job file)": "src/briefing/card_audit.py",
    "perception extract (run header)": "src/ai_layer/perception_extract_job.py",
    "keyword triage (run header, fresh and resumed)": "src/ai_layer/triage_job.py",
    "source tags (run header, fresh and resumed)": "src/ai_layer/source_tags_job.py",
    "keyword parts (set listing)": "src/api/diagnostics/keywords.py",
}


@pytest.mark.parametrize(("split", "want"), [(True, split_gate.COVERS_MAIN), (False, split_gate.COVERS_WHOLE)])
def test_covers_follows_the_split_check(monkeypatch, split, want):
    monkeypatch.setattr(split_gate, "library_is_split", lambda: split)
    assert split_gate.covers() == want


def test_covers_fails_closed_when_the_check_cannot_look(monkeypatch):
    from src.database import segment_search

    def boom():
        raise OSError("unreadable")

    monkeypatch.setattr(segment_search, "active", boom)
    assert split_gate.covers() == split_gate.COVERS_MAIN


def test_the_main_part_wording_is_plain():
    assert "segment" not in split_gate.COVERS_MAIN.lower()  # invariant #8: plain words


@pytest.mark.parametrize("name", list(_PRODUCERS))
def test_every_named_file_writes_the_field(name):
    src = (_ROOT / _PRODUCERS[name]).read_text(encoding="utf-8")
    want = 2 if "fresh and resumed" in name else 1
    assert src.count('"library_covers"') >= want, name


def test_a_run_header_carries_it(monkeypatch):
    """Behaviour, not only source: the keyword-triage header as the job builds it."""
    import src.ai_layer.triage_job as tj

    monkeypatch.setattr(split_gate, "library_is_split", lambda: True)
    assert tj._covers() == split_gate.COVERS_MAIN
