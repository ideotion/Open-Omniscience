"""Row 1169: a translated Help document stays in step with its English, section by section.

``tests/test_help_docs_translated.py`` proves each translation has the English heading SKELETON. That is not enough: between
2026-11-14 and 2026-12-16 English-only commits changed the user manual and the quick start (custody key rotation, the
diagnostics parts, the source-qualification export fields, the locked wipe, the backup re-read, ...) and every translation
kept its skeleton while saying less than the English (rows 1167/1168). This test reads the shape of each section and what a
translation cannot translate, and so must carry over unchanged:

* every inline code span of an English section (commands, paths, variables, endpoints, numbers in code) must appear in the
  same section of the translation, as often as in the English;
* every line of a code fence must appear in the same section of the translation, except a line that is only a ``#``
  comment (a translation may translate those); a comment trailing a command stays English, since it carries meaning
  such as an exit code;
* the section's list items, table rows and paragraphs (blocks between blank lines) must be as many as in the English;
  the text before the first heading is left out of the paragraph count, since a translation opens with its AI-written banner.

What it cannot see: prose. A sentence dropped from inside a paragraph or a list item, with no code span in it, leaves every
count the same (the 2026-12-21 reads of rows 1167/1168 found two such passages in four languages after this check passed).
A code span broken across a line is not read either, nor a fence indented four spaces or more. Passing this test says the shape and the code agree with the English,
not that the translation says everything the English says; that is what the reads of each PR are for.

Sections are the text between headings outside code fences, in order (the skeleton test guarantees they pair up). A
difference that is right on purpose goes in ``EXPECTED`` with its reason; the listing is exact, like ``PARTIAL``, so it
cannot go stale. An English edit to a translated Help document therefore carries its eleven translations in the same PR.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_DOCS = _ROOT / "docs"

_FENCE = re.compile(r"^\s{0,3}(```+|~~~+)")
_HEADING = re.compile(r"^(#{1,6}) +(.*\S)\s*$")
_CODE = re.compile(r"`([^`\n]+)`")
_ITEM = re.compile(r"^\s*(?:[-*+]|\d+\.)\s")

#: (file, lang, English heading) -> why the difference is correct. Exact: a fixed difference leaves the list in its commit.
EXPECTED: dict[tuple[str, str, str], str] = {}


def _translated() -> list[tuple[str, str]]:
    """(file, lang) for every translation on disk of a served Help document."""
    from src.api.main import _DOCS as DOCS

    files = sorted({meta["file"] for meta in DOCS.values() if not meta.get("english_only")})
    langs = sorted(p.name for p in (_DOCS / "i18n").iterdir() if p.is_dir())
    return [(f, lg) for f in files for lg in langs if (_DOCS / "i18n" / lg / f).exists()]


def _fence_toggle(line: str, opener: str | None) -> str | None:
    """The open fence's marker after ``line``: a fence closes only on its own marker character, at least as long."""
    m = _FENCE.match(line)
    if not m:
        return opener
    mark = m.group(1)
    if opener is None:
        return mark
    return None if mark[0] == opener[0] and len(mark) >= len(opener) and not line.strip()[len(mark):].strip() else opener


def sections(text: str) -> list[tuple[str, list[str]]]:
    """[(heading or "", body lines)] split at headings outside code fences; the first entry is the text before any heading."""
    out: list[tuple[str, list[str]]] = [("", [])]
    opener: str | None = None
    for line in text.splitlines():
        was_open = opener is not None
        opener = _fence_toggle(line, opener)
        m = None if (was_open or opener is not None) else _HEADING.match(line)
        if m:
            out.append((m.group(2), []))
        else:
            out[-1][1].append(line)
    return out


def _fence_lines(lines: list[str]) -> Counter[str]:
    """The code lines inside the section's fences, stripped; ``#`` comment lines left out (they may be translated)."""
    out: Counter[str] = Counter()
    opener: str | None = None
    for line in lines:
        was_open = opener is not None
        opener = _fence_toggle(line, opener)
        if was_open and opener is not None and line.strip() and not line.lstrip().startswith("#"):
            out[line.strip()] += 1
    return out


def _paragraphs(lines: list[str]) -> int:
    return sum(1 for block in "\n".join(lines).split("\n\n") if block.strip())


def section_gaps(english: str, draft: str) -> list[tuple[str, str]]:
    """[(English heading, what the draft lacks)] for each section whose code spans, code-fence lines, list items, table rows or paragraphs fall short."""
    en, tr = sections(english), sections(draft)
    if len(en) != len(tr):
        return [("", f"{len(tr) - 1} headings against the English {len(en) - 1} (the skeleton test names the first)")]
    gaps: list[tuple[str, str]] = []
    for (head, a), (_, b) in zip(en, tr, strict=True):
        missing = Counter(_CODE.findall("\n".join(a))) - Counter(_CODE.findall("\n".join(b)))
        fenced = _fence_lines(a) - _fence_lines(b)
        items = (sum(1 for x in a if _ITEM.match(x)), sum(1 for x in b if _ITEM.match(x)))
        rows = (sum(1 for x in a if x.strip().startswith("|")), sum(1 for x in b if x.strip().startswith("|")))
        paras = (_paragraphs(a), _paragraphs(b)) if head else (0, 0)
        why = []
        if missing:
            why.append("code spans missing: " + ", ".join(f"`{k}`" + (f" x{v}" if v > 1 else "") for k, v in sorted(missing.items())))
        if fenced:
            why.append("code-fence lines missing: " + ", ".join(f"«{k}»" for k in sorted(fenced)))
        if items[0] != items[1]:
            why.append(f"{items[1]} list items, the English {items[0]}")
        if rows[0] != rows[1]:
            why.append(f"{rows[1]} table rows, the English {rows[0]}")
        if paras[0] != paras[1]:
            why.append(f"{paras[1]} paragraphs, the English {paras[0]} (a paragraph split or merged on purpose goes in EXPECTED)")
        if why:
            gaps.append((head, "; ".join(why)))
    return gaps


@pytest.mark.parametrize(("file", "lang"), _translated())
def test_each_translated_section_carries_the_english_sections_code_lists_and_tables(file, lang):
    english = (_DOCS / file).read_text(encoding="utf-8")
    draft = (_DOCS / "i18n" / lang / file).read_text(encoding="utf-8")
    found = {(file, lang, head): why for head, why in section_gaps(english, draft)}
    expected = {k: v for k, v in EXPECTED.items() if k[:2] == (file, lang)}
    unexpected = {k[2]: v for k, v in found.items() if k not in expected}
    assert not unexpected, (
        f"docs/i18n/{lang}/{file} says less than docs/{file} in {len(unexpected)} section(s): "
        + " | ".join(f"«{h}»: {w}" for h, w in unexpected.items())
        + ". Carry the English change into the translation (an English Help edit carries its eleven translations);"
        " a difference that is right on purpose goes in EXPECTED with its reason."
    )
    stale = sorted(k[2] for k in expected if k not in found)
    assert not stale, f"EXPECTED lists differences docs/i18n/{lang}/{file} no longer has: {stale}; remove them"


def test_the_check_reddens_by_name_when_a_code_span_or_a_list_item_goes_missing():
    """Mutation check on a real document: drop one code span, then one list item, and the section is named."""
    english = (_DOCS / "QUICKSTART.md").read_text(encoding="utf-8")
    assert section_gaps(english, english) == []
    span = _CODE.search(english)
    assert span is not None
    head = next(h for h, body in sections(english) if span.group(0) in "\n".join(body))
    dropped = english.replace(span.group(0), "x", 1)
    assert any(h == head and f"`{span.group(1)}`" in w for h, w in section_gaps(english, dropped)), section_gaps(english, dropped)
    lines = english.splitlines()
    idx = next(i for i, line in enumerate(lines) if _ITEM.match(line) and "`" not in line)
    assert section_gaps(english, "\n".join(lines[:idx] + lines[idx + 1 :])), "a removed list item went unnoticed"
    # and a dropped paragraph: join two blocks of one section into one, so only the paragraph count changes
    lines = english.splitlines()
    gap = next(
        i for i in range(1, len(lines) - 1)
        if lines[i] == "" and lines[i - 1].strip() and lines[i + 1].strip()
        and not _HEADING.match(lines[i - 1]) and not _HEADING.match(lines[i + 1]) and "`" not in lines[i - 1] + lines[i + 1]
    )
    shorter = "\n".join(lines[:gap] + lines[gap + 1 :])
    assert any("paragraphs" in w for _, w in section_gaps(english, shorter)), section_gaps(english, shorter)


def test_the_check_reddens_on_a_missing_table_row_or_fence_line_but_not_a_translated_fence_comment():
    """Mutation check on the user manual: a dropped table row and a changed command line are named; a comment is free."""
    english = (_DOCS / "USER_MANUAL.md").read_text(encoding="utf-8")
    assert section_gaps(english, english) == []
    lines = english.splitlines()
    row = next(i for i, line in enumerate(lines) if line.strip().startswith("|") and "---" not in line and i > 0
               and lines[i - 1].strip().startswith("|") and "`" not in line)
    assert any("table rows" in w for _, w in section_gaps(english, "\n".join(lines[:row] + lines[row + 1 :])))
    old = "python scripts/verify_custody.py custody_bundle.json [--pin] [--accept-unendorsed-rotation]"
    assert old in english
    found = section_gaps(english, english.replace(old, "python scripts/verify_custody.py custody_bundle.json [--pin]"))
    assert any("code-fence lines missing" in w and "--accept-unendorsed-rotation" in w for _, w in found), found
    quick = (_DOCS / "QUICKSTART.md").read_text(encoding="utf-8")
    lines = quick.splitlines()
    opener: str | None = None
    at = None
    for i, line in enumerate(lines):
        was_open = opener is not None
        opener = _fence_toggle(line, opener)
        if was_open and opener is not None and line.lstrip().startswith("#"):
            at = i
            break
    assert at is not None
    lines[at] = lines[at].split("#")[0] + "# traduit"
    assert section_gaps(quick, "\n".join(lines)) == []
