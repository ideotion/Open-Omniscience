"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

:mod:`src.ingest.date_patterns`: the two htmldate patterns carry 1.11.0's bounds before any page is read, and written dates read as before.
"""

from __future__ import annotations

import re
import subprocess
import sys

import htmldate.core
import htmldate.extractors
import pytest

from src.ingest import date_patterns
from src.ingest.extract import extract_article


def test_the_installed_patterns_are_bounded():
    assert date_patterns.BOUNDED, "htmldate's patterns changed: read src/ingest/date_patterns.py before moving its range"
    text, copyright_ = htmldate.extractors.TEXT_PATTERNS, htmldate.core.COPYRIGHT_PATTERN
    for pattern in (text, copyright_):
        assert not re.search(r"(?<!\\)[*+]|\{\d+,\}", pattern.pattern), pattern.pattern
        assert pattern.flags & re.UNICODE
    assert text.flags & re.IGNORECASE
    assert re.findall(r"(\S| )\{0,9\}", text.pattern) == ["]", " ", " ", " ", " ", " "] and "[ :]{0,9}?" in text.pattern
    assert copyright_.pattern.count(r"\D{0,99}") == 1


def test_importing_the_extractor_is_enough():
    code = "import src.ingest.extract, htmldate.extractors as x, htmldate.core as c; print('{0,9}' in x.TEXT_PATTERNS.pattern, '{0,99}' in c.COPYRIGHT_PATTERN.pattern)"
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True)
    assert run.stdout.split()[-2:] == ["True", "True"]


@pytest.mark.parametrize("text", [r"on *?([0-9]+)", r"updated\s*([0-9]+)"])
def test_a_pattern_it_was_not_written_for_is_left_alone_and_said(monkeypatch, caplog, text):
    other = re.compile(text)
    monkeypatch.setattr(htmldate.extractors, "TEXT_PATTERNS", other)
    assert date_patterns.bound_date_patterns() is False
    assert htmldate.extractors.TEXT_PATTERNS is other and "left as they are" in caplog.text


@pytest.mark.parametrize("written", [
    "Updated: 3.4.2026", "published 03/04/2026", "Stand: 3.4.2026", "Veröffentlicht am 03.04.2026", "güncelleme tarihi: 03.04.2026",
    "yayınlanma   tarihi  :  3.4.2026", "03.04.2026 tarihinde güncellendi", "3/4/2026'de yayınlandı",
])
def test_a_written_date_is_read_as_before(written):
    text = "The council voted on the budget after a long debate in the chamber. " * 12
    doc = extract_article(f"<html><head><title>A story</title></head><body><article><p>{text}</p><p>{written}</p></article></body></html>")
    assert doc is not None and str(doc.published_at) == "2026-04-03 00:00:00"
