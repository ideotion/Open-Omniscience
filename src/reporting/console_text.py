"""Text from a bundle, made safe to print on a console beside a verdict (row 199).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The offline verifiers print fields a bundle supplies (a case name, an item id, a reason that quotes one) next to
their own ``VERIFIED`` line. Printed raw, a tampered bundle whose case name holds a newline and the text
``VERIFIED       : True`` draws a fake verdict above the real ``False`` one; a carriage return, an ANSI escape, a
Unicode line or paragraph separator or a bidi override can do the same by moving the cursor, erasing, or reordering
what is shown. So every character that is not plain printable text is written as its escape, and the backslash
itself is doubled, so an escape the bundle wrote as text cannot pass for one this function made. Standard library
only, because the verifiers are meant to run without the app.
"""

from __future__ import annotations

import unicodedata

# Cc: C0/C1 controls (newline, CR, ESC, DEL...); Cf: format characters (bidi overrides, zero-width joiners);
# Zl/Zp: U+2028/U+2029; Cs: lone surrogates; Co/Cn: private use and unassigned, which a console may draw as anything.
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"})

#: Row 1214 (round 6 reads): set by :func:`use_stream` when the console is not UTF-8. Every non-ASCII character is then
#: written as its escape HERE, so what is measured is what is printed (the stream's own backslashreplace would print
#: an unencodable character as a 6- or 10-column escape the width count never saw).
_ascii_only = False


def use_stream(stream) -> None:
    """Measure and escape for ``stream``: a console that is not UTF-8 gets ASCII only (see ``_ascii_only``)."""
    global _ascii_only
    enc = (getattr(stream, "encoding", None) or "").lower().replace("_", "-")
    _ascii_only = enc not in ("utf-8", "utf8", "utf-8-sig")


def console_safe(value: object) -> str:
    """``str(value)`` with every non-printing character escaped and backslashes doubled; one line, always."""
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif unicodedata.category(ch) in _UNSAFE_CATEGORIES or (_ascii_only and ord(ch) > 0x7E):
            code = ord(ch)
            out.append(
                f"\\x{code:02x}"
                if code < 0x100
                else f"\\u{code:04x}"
                if code < 0x10000
                else f"\\U{code:08x}"
            )
        else:
            out.append(ch)
    return "".join(out)


FIELD_MAX = 64


def display_width(text: str) -> int:
    """Terminal columns ``text`` takes once escaped (row 1214's security reads): an escaped character counts as long as
    its escape, any other non-ASCII character 2, ASCII 1. An over-count is safe (a field is cut sooner), an under-count
    is not."""
    return sum(_char_width(ch) for ch in str(text))


def _char_width(ch: str) -> int:
    # the ESCAPE first (round 5 reads): a private-use, unassigned or format character prints as its escape, whatever
    # its East Asian width says, so it takes the escape's columns (a soft hyphen 4, U+E000 6, U+F0000 10)
    shown = console_safe(ch)
    if shown != ch:
        return len(shown)
    # any other non-ASCII character counts 2 (round 6 reads): terminals and Unicode versions disagree on which symbols
    # are wide (hexagrams, emoji, regional indicators, ambiguous letters), and an over-count only cuts a field sooner
    return 1 if ord(ch) < 0x80 else 2


_HEX = frozenset("0123456789abcdefABCDEF")


def console_field(value: object, limit: int = FIELD_MAX, *, whole_hex: bool = True) -> str:
    """A bundle-supplied field for a ``label : value`` line, cut so that its ESCAPED form fits ``limit`` characters.

    Escaping (``console_safe``, applied once to the whole line by the caller) keeps a field on ONE logical line, but a
    long one still soft-wraps on a terminal, and padding can place ``VERIFIED       : True`` at the start of a visual
    row. So a value longer than ``limit`` is cut and says how much was left out (the file holds it whole). A value made
    only of hex digits is shown in full -- keys and hashes are compared by eye against known ones, and no hex text can
    spell a verdict. Returns RAW text: the caller escapes the line, so nothing is escaped twice.
    """
    text = str(value)
    # row 1214 (security read): ``whole_hex=False`` for a field that is not a key or a hash (a query, a word): there a
    # long hex value is cut like any other, since it could push the NEXT field to the start of a visual row
    if (whole_hex and text and set(text) <= _HEX) or display_width(text) <= limit:
        return text
    # row 1227 (security read): the note saying how much was cut counts inside ``limit`` too, so a cut field never
    # makes its line longer than ``limit`` allows (a longer line soft-wraps, and the wrapped row starts at column 0)
    note = f" ... (+{len(text)} more characters, shown whole in the file)"
    room = max(0, limit - display_width(note))
    kept, used = 0, 0
    for ch in text:
        width = _char_width(ch)
        if used + width > room:
            break
        kept += 1
        used += width
    return text[:kept] + f" ... (+{len(text) - kept} more characters, shown whole in the file)"


def console_wrap(text: object, *, first: str, rest: str, width: int = 79) -> list[str]:
    """Row 1227: ``text`` (raw, escaped later by the caller's ``console_safe``) as lines of at most ``width`` terminal
    columns, the first led by ``first`` and every other by ``rest``. ``rest`` must start with a space, so no row the
    terminal draws for a bundle's text can begin at column 0 (where a forged ``VERIFIED`` would read as a verdict);
    nothing is cut, so a long issue keeps every word. A line breaks after its last space when it has one (the space
    stays at the end of the line, so joining the lines gives the text back), else between two characters.

    The width is fixed, not read from the terminal: the guarantee holds on a terminal of ``width + 1`` columns or
    more (80 by default), the same assumption as ``console_field``'s cut; a narrower terminal folds the line again."""
    if not rest.startswith(" "):
        raise ValueError("continuation lines must be indented")
    lines: list[str] = []
    chunk: list[str] = []
    prefix, used = first, display_width(first)
    rest_w = display_width(rest)
    for ch in str(text):
        w = _char_width(ch)
        if chunk and used + w > width:
            cut = len(chunk)
            space = "".join(chunk).rfind(" ")
            if 0 <= space < len(chunk) - 1:
                carry_w = sum(_char_width(c) for c in chunk[space + 1:])
                if rest_w + carry_w + w <= width:
                    cut = space + 1
            lines.append(prefix + "".join(chunk[:cut]))
            chunk = chunk[cut:]
            prefix, used = rest, rest_w + sum(_char_width(c) for c in chunk)
        chunk.append(ch)
        used += w
    lines.append(prefix + "".join(chunk))
    return lines


def result_line(code: int, meaning: str, *, label: int = 15) -> str:
    """Row 1227 (coordinator ruling): every offline verifier ends with this line, built from its own exit code and
    fixed words only, never from the bundle, so the last line on the screen is always the checker's own verdict."""
    return f"{'RESULT':<{label}}: {meaning} (exit code {code})"
