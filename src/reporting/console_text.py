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


def console_safe(value: object) -> str:
    """``str(value)`` with every non-printing character escaped and backslashes doubled; one line, always."""
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif unicodedata.category(ch) in _UNSAFE_CATEGORIES:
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
    """Terminal columns ``text`` takes once escaped (row 1214's security read): a wide or fullwidth character (CJK,
    most emoji) and an East-Asian-ambiguous one, which CJK terminals draw wide, count 2; every other character counts
    as long as its escape. An over-count is safe here (a field is cut sooner), an under-count is not."""
    return sum(_char_width(ch) for ch in str(text))


def _char_width(ch: str) -> int:
    # the ESCAPE first (round 5 reads): a private-use, unassigned or format character prints as its escape, whatever
    # its East Asian width says, so it takes the escape's columns (a soft hyphen 4, U+E000 6, U+F0000 10)
    shown = console_safe(ch)
    if shown != ch:
        return len(shown)
    # regional indicators are drawn two wide by emoji-aware terminals though Unicode calls them narrow
    if unicodedata.east_asian_width(ch) in ("W", "F", "A") or 0x1F1E6 <= ord(ch) <= 0x1F1FF:
        return 2
    return 1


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
    kept, used = 0, 0
    for ch in text:
        width = _char_width(ch)
        if used + width > limit:
            break
        kept += 1
        used += width
    return text[:kept] + f" ... (+{len(text) - kept} more characters, shown whole in the file)"
