"""Row 533 D2: the weekday and relative-word scans are skipped only when they cannot match.

``_extract`` now asks ``_any_present`` before running ``_WD_RE`` / ``_REL_RE``. A wrong
"absent" would drop dates silently, so these tests pin the three conditions Plan set:

1. the pre-check's names come from the SAME table each regex is built from, and every
   alternative of the regex is covered (so a name added later cannot escape the check);
2. the check reads exactly the text the regex scans: the same truncated slice, the same
   ``lower()``, no other normalisation;
3. every name a token pass cannot see (two words, a dot, an Indic combining mark) is in
   the substring branch, never the token branch.

And the property itself: wherever either regex matches, in any casing and any of the twelve
languages' scripts and punctuation, the pre-check says "present".
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.analytics.golden_output import load_fixture
from src.timemap import dateextract as de

_TABLES = (
    ("relative", de._REL_RE, 1, de._REL_WORDS, de._REL_PRESENCE),
    ("weekday", de._WD_RE, 2, de._WEEKDAYS, de._WD_PRESENCE),
)


def _alternatives(rx: re.Pattern, group: int) -> set[str]:
    """The name alternation of ``rx``, read back out of the compiled pattern's own source."""
    src = rx.pattern
    body = src.split(r"\b(")[1].split(r")\b")[0] if group == 1 else src.split(r"?(")[1].split(r")\b")[0]
    return {a.replace("\\", "") for a in body.split("|")}


@pytest.mark.parametrize("kind,rx,group,table,presence", _TABLES, ids=[t[0] for t in _TABLES])
def test_every_alternative_of_the_regex_is_covered_by_the_pre_check(kind, rx, group, table, presence):
    token, scan = presence
    alts = _alternatives(rx, group)
    assert alts == set(table), kind  # the regex is built from the table, nothing else
    assert {de._sigma_fold(a.lower()) for a in alts} == set(token) | set(scan), kind
    assert not (set(token) & set(scan)), kind


@pytest.mark.parametrize("kind,rx,group,table,presence", _TABLES, ids=[t[0] for t in _TABLES])
def test_names_a_token_pass_cannot_see_take_the_substring_branch(kind, rx, group, table, presence):
    token, scan = presence
    for name in token:
        assert de._TOKEN_RE.fullmatch(name), (kind, name)
    for name in scan:
        assert not de._TOKEN_RE.fullmatch(name), (kind, name)
    # The shapes Plan named: two words, a dot, a combining mark. Each is in the substring branch.
    shaped = [
        n for n in table
        if " " in n or "." in n or any(unicodedata.category(c).startswith("M") for c in n)
    ]
    assert shaped, kind  # both tables carry Indic forms with marks
    assert all(de._sigma_fold(n.lower()) in scan for n in shaped), kind


def _present(text: str, presence) -> bool:
    """The pre-check exactly as _extract asks it."""
    return de._any_present(*de._presence_view(*de._scan_tokens(text)), presence)


def _contexts(word: str) -> list[str]:
    return [
        # A cased letter after a case-ignorable mark: str.lower() then keeps a capital sigma
        # medial in the whole text while the loop lowers the match alone to a final one.
        f"{word}.Αθήνα",
        f"{word}’Α ΠΡΩΙ",
        f"{word}'B",
        f"{word}·x",
        word,
        f"x {word} y",
        f"({word}).",
        f"«{word}»,",
        f"next {word}; last {word}",
        f"، {word} ؟",          # Arabic comma and question mark
        f"। {word} ॥",          # Devanagari / Bengali danda
        f"。{word}、",           # CJK full stop and comma
        f"‏{word}‏",  # right-to-left mark around it
        f"{word}\n\n{word.upper()}",
    ]


def _casings(word: str) -> set[str]:
    return {word, word.upper(), word.title(), word.swapcase(), word.casefold(), word.capitalize()}


def _would_yield(rx: re.Pattern, group: int, table: dict, text: str) -> bool:
    """Whether the extraction loop would act on a match: it lowers the match and skips a key its table lacks."""
    return any(m.group(group).lower() in table for m in rx.finditer(text))


@pytest.mark.parametrize("kind,rx,group,table,presence", _TABLES, ids=[t[0] for t in _TABLES])
def test_the_pre_check_never_says_absent_where_the_regex_matches(kind, rx, group, table, presence):
    strict_misses = []
    for name in table:
        for cased in _casings(name):
            for text in _contexts(cased):
                if _present(text, presence):
                    continue
                if _would_yield(rx, group, table, text):
                    pytest.fail(f"{kind}: pre-check said absent, the loop would act: {text!r}")
                if rx.search(text):
                    strict_misses.append(text)
    # A regex hit the loop discards is the dotless-i class (re.I is wider than lower()). The
    # month narrowing documents the same class; it may exist, but it never yields a date.
    for text in strict_misses:
        assert not _would_yield(rx, group, table, text), text


_FILLER = ["ΑΘΗΝΑ", "Αθήνα", "the", "council", "met", "le", "der", "el", "в", "في", "और", "এবং", "会议", "会議", "1", "2026", "-"]
_SEPS = [" ", ", ", ". ", "\n", "، ", "। ", "。", "、", "(", ")", "\u00a0", "'", "’", ".", "·"]


@settings(max_examples=400, deadline=None)
@given(st.data())
def test_property_random_texts_from_every_table(data):
    names = sorted(set(de._REL_WORDS) | set(de._WEEKDAYS))
    parts = data.draw(st.lists(st.sampled_from(names + _FILLER), min_size=1, max_size=12))
    case = data.draw(st.sampled_from([str, str.upper, str.title, str.swapcase]))
    seps = data.draw(st.lists(st.sampled_from(_SEPS), min_size=len(parts), max_size=len(parts)))
    text = "".join(case(p) + s for p, s in zip(parts, seps, strict=True))
    for _kind, rx, group, table, presence in _TABLES:
        if _would_yield(rx, group, table, text):
            assert _present(text, presence), text


def test_the_scan_reads_the_same_slice_the_regex_scans():
    """A weekday only past _MAX_SCAN is out of the window for both, and in it for both."""
    pad = "the committee met and the officials confirmed the policy again " * 1200
    assert len(pad) > de._MAX_SCAN
    anchor = date(2026, 11, 25)
    beyond = pad[: de._MAX_SCAN + 200] + " on Monday "
    inside = "on Monday " + pad
    assert de.extract_dates(beyond, today=anchor, anchor=anchor, language="en") == []
    assert de.extract_dates(inside, today=anchor, anchor=anchor, language="en")


def test_golden_fixture_dates_are_identical_with_the_pre_check_forced_on(monkeypatch):
    """The differential over all twelve languages' golden articles (and the special file)."""
    arts = load_fixture()["articles"]
    anchor = date(2026, 11, 25)

    def run():
        return [
            de.extract_dates(a["text"], today=anchor, anchor=anchor, language=a["language"])
            for a in arts
        ]

    with_check = run()
    monkeypatch.setattr(de, "_any_present", lambda *_a: True)
    assert run() == with_check
    assert {a["language"] for a in arts} >= {"ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh"}


def test_the_month_differential_seam_still_reaches_extract(monkeypatch):
    """test_dateextract_month_narrowing plants its broken and full scans on _months_from.
    If _extract stopped calling it, those differentials would pass without testing anything."""
    calls = []
    real = de._months_from
    monkeypatch.setattr(de, "_months_from", lambda lo, tk: calls.append(1) or real(lo, tk))
    de.extract_dates("on 11 September 2001", today=date(2026, 11, 25), language="en")
    assert calls


@pytest.mark.parametrize("text", ["ΧΘΕΣ.Αθήνα σεισμός", "ΧΘΕΣ’Α ΠΡΩΙ", "ΧΤΕΣ·Α"])
def test_greek_final_sigma_in_capitals_before_a_mark_still_dates(text, monkeypatch):
    """The independent read's reproduction: the whole-text lower() keeps the sigma medial,
    the loop lowers the match alone to "χθες". The pre-check must not skip it."""
    anchor = date(2026, 11, 20)
    got = de.extract_dates(text, today=anchor, anchor=anchor, language="el")
    monkeypatch.setattr(de, "_any_present", lambda *_a: True)
    assert got == de.extract_dates(text, today=anchor, anchor=anchor, language="el")
    assert got[0], text  # a date is found, not two empty lists agreeing
